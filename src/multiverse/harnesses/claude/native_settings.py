"""The Claude settings of a launch: what the person set, merged, checked by mv2 and by Claude itself.

Claude keeps only the last --settings, and one bad value can make it drop them all without an error. So mv2 merges
every source into one object, checks what it can, and asks Claude to load a copy of it before the launch.
"""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time

from ...store import open_regular
from ..launch_config import launch_executable, managed_environment, merge_native_settings
from ..types import LaunchRefused
from .launch import filled, local_path

FILE_BYTES = 1 << 20
# Lists that only add up. A person's own sources may also add to the sandbox's lists of what is allowed; a plugin's
# may not, since that would widen a sandbox.
PLUGIN_LISTS = (('hooks', '*'), ('permissions', 'allow'), ('permissions', 'ask'), ('permissions', 'deny'),
                ('permissions', 'additionalDirectories'), ('sandbox', 'filesystem', 'denyRead'),
                ('sandbox', 'filesystem', 'denyWrite'), ('sandbox', 'network', 'deniedDomains'))
PERSON_LISTS = (*PLUGIN_LISTS, ('sandbox', 'filesystem', 'allowRead'), ('sandbox', 'filesystem', 'allowWrite'),
                ('sandbox', 'network', 'allowedDomains'), ('sandbox', 'network', 'allowUnixSockets'),
                ('sandbox', 'excludedCommands'))
MANAGED_ONLY = re.compile(r'allowManaged.+Only')
RULE = re.compile(r'[^\s()]+(\(.+\))?', re.DOTALL)
PATH_RULE = re.compile(r'(Read|Edit|Write|Glob|Grep|LS|NotebookEdit|NotebookRead|MultiEdit)\((/[^/].*|/)\)', re.DOTALL)
PATH_LISTS = ('allowRead', 'allowWrite', 'denyRead', 'denyWrite')
GLOB = re.compile(r'[*?\[\]{}!()\\]')
# Settings that run a person's own command to sign in. Claude 2.1.334 runs some of them as it starts, whatever keeps
# hooks out, so the copy it checks has none of them, nor the variables that choose when they run.
SIGN_IN = ('apiKeyHelper', 'awsAuthRefresh', 'awsCredentialExport', 'gcpAuthRefresh', 'otelHeadersHelper',
           'proxyAuthHelper')
SWITCHES = ('CLAUDE_CODE_SAFE_MODE', 'CLAUDE_CODE_SIMPLE')  # either turns the mod off
MOD_NAME = 'multiverse'


class Additive(tuple):
    """Settings paths whose lists may be joined, where "*" stands for any key."""
    def __contains__(self, path):
        return any(len(known) == len(path) and all(a in ('*', b) for a, b in zip(known, path)) for known in self)


def on(value):
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def read(where, text, workspace):
    """One --settings value, a file or JSON, as (settings, its folder or None). Raises LaunchRefused."""
    if text.strip().startswith('{'):
        folder, raw = None, text
    else:
        path = local_path(text, workspace)
        folder = path.parent
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise LaunchRefused(f'{where}: {path} is not a file')
                data = stream.read(FILE_BYTES + 1)
        except OSError as error:
            raise LaunchRefused(f'{where}: {path} cannot be read ({error.strerror})') from None
        if len(data) > FILE_BYTES:
            raise LaunchRefused(f'{where}: {path} is larger than 1 MiB')
        where, raw = f'{where} {path}', data
    try:
        raw = raw.decode('utf-8-sig') if isinstance(raw, bytes) else raw
        found = json.loads(raw)
        json.dumps(found, allow_nan=False).encode()
    except (ValueError, RecursionError):
        raise LaunchRefused(f'{where}: this is not valid JSON') from None
    if not isinstance(found, dict):
        raise LaunchRefused(f'{where}: the settings must be a JSON object')
    return where, found, folder


def shape(where, settings):
    """Refuse what Claude would drop in part without an error. Raises LaunchRefused naming keys, never values."""
    def refuse(key, what):
        raise LaunchRefused(f'{where}: {key} {what}')

    for key in ('permissions', 'env', 'hooks', 'sandbox', 'enabledPlugins'):
        if not isinstance(settings.get(key, {}), dict):
            refuse(key, 'must be an object')
    permissions = settings.get('permissions', {})
    for key in ('allow', 'ask', 'deny'):
        rules = permissions.get(key, [])
        if not isinstance(rules, list):
            refuse(f'permissions.{key}', 'must be a list of rules')
        for number, rule in enumerate(rules, 1):
            if not isinstance(rule, str) or not RULE.fullmatch(rule.strip()):
                refuse(f'permissions.{key}', f'has a rule Claude would ignore (number {number}). Write it as Tool or Tool(what)')
    folders = permissions.get('additionalDirectories', [])
    if not isinstance(folders, list) or not all(isinstance(item, str) for item in folders):
        refuse('permissions.additionalDirectories', 'must be a list of folders')
    for key in ('filesystem', 'network'):
        if not isinstance(settings.get('sandbox', {}).get(key, {}), dict):
            refuse(f'sandbox.{key}', 'must be an object')
    for key, value in settings.get('env', {}).items():
        if not isinstance(value, (str, int, float)):
            refuse(f'env.{key}', 'must be text')
    for key, kind, what in (('disableAllHooks', bool, 'true or false'), ('outputStyle', str, 'text')):
        if key in settings and not isinstance(settings[key], kind):
            refuse(key, f'must be {what}')
    for key in SIGN_IN:
        if not isinstance(settings.get(key, ''), str):
            refuse(key, 'must be text')
    if settings.get('crossSessionInbound', 'accept') not in ('accept', 'hold', 'refuse'):
        refuse('crossSessionInbound', 'must be accept, hold or refuse')


# A person's keys whose values can't hold a secret. Any other key puts a launch's settings in a private file.
PUBLIC = frozenset("""model effortLevel outputStyle language theme verbose tui viewMode alwaysThinkingEnabled fastMode
    includeCoAuthoredBy includeGitInstructions respectGitignore cleanupPeriodDays autoCompactEnabled autoMemoryEnabled
    prefersReducedMotion spinnerTipsEnabled crossSessionInbound disableAllHooks availableModels fallbackModel
    permissions.defaultMode permissions.additionalDirectories permissions.disableBypassPermissionsMode
    permissions.disableAutoMode sandbox.enabled sandbox.failIfUnavailable sandbox.autoAllowBashIfSandboxed
    sandbox.allowUnsandboxedCommands sandbox.enableWeakerNestedSandbox sandbox.enableWeakerNetworkIsolation
    sandbox.filesystem.allowRead sandbox.filesystem.allowWrite sandbox.filesystem.denyRead sandbox.filesystem.denyWrite
    sandbox.network.allowedDomains sandbox.network.deniedDomains sandbox.network.allowUnixSockets
    sandbox.network.allowAllUnixSockets sandbox.network.allowLocalBinding sandbox.network.strictAllowlist""".split())
# A rule that names a site counts as public, whatever the site: keeping them private isn't mv2's job (user, 2026-12-05).
PUBLIC_RULE = re.compile(r'[\w*-]+|(Read|Edit|Write|MultiEdit|NotebookEdit|Glob|Grep)\(.*\)|WebFetch\(domain:[^)]*\)')


def may_hold_secret(settings, inside=''):
    """Whether a person's settings could hold a secret, going by the keys known not to."""
    def secret(name, value):
        if name in ('permissions', 'sandbox', 'sandbox.filesystem', 'sandbox.network') and isinstance(value, dict):
            return may_hold_secret(value, f'{name}.')
        if name in ('permissions.allow', 'permissions.ask', 'permissions.deny'):
            return not all(isinstance(rule, str) and PUBLIC_RULE.fullmatch(rule) for rule in value)
        return name not in PUBLIC or isinstance(value, dict) or isinstance(value, list) and not all(isinstance(item, str) for item in value)
    return any(secret(inside + key, value) for key, value in settings.items())


def rooted(where, settings, folder):
    """The settings with paths that Claude reads from a settings file's own folder written in full.

    Claude reads `/x` in a rule, and a relative sandbox path, from that folder. Merged settings have no file, and
    there such a path protects nothing, so one that isn't from a file is refused. Raises LaunchRefused."""
    def full(key, path, rule=False):
        if folder is None:
            raise LaunchRefused(f'{where}: {key} has a path that Claude would never match. Start it with '
                                f'{"//" if rule else "/ or ~/"} and write it in full')
        if GLOB.search(str(folder)):
            raise LaunchRefused(f'{where}: {key} has a relative path, and its folder has a character Claude reads as a '
                                'pattern. Write the path in full')
        return f'{folder}/{path}'

    settings = json.loads(json.dumps(settings))
    permissions = settings.get('permissions', {})
    for key in ('allow', 'ask', 'deny'):
        for index, rule in enumerate(permissions.get(key, [])):
            if match := PATH_RULE.fullmatch(rule.strip()):
                path = full(f'permissions.{key}', match[2].lstrip('/'), rule=True)
                permissions[key][index] = f'{match[1]}(/{path})'
    filesystem = settings.get('sandbox', {}).get('filesystem', {})
    for key in PATH_LISTS:
        entries = filesystem.get(key)
        for index, path in enumerate(entries if isinstance(entries, list) else ()):
            if isinstance(path, str) and path and not path.startswith(('/', '~')):
                entries[index] = full(f'sandbox.filesystem.{key}', path[2:] if path.startswith('./') else path)
    return settings


def fold(definition, native_settings, arguments, workspace, *, values=None, storage=(), unset=()):
    """What the person set, from settings.native_settings and every --settings, as one object, and where it is from.

    Raises LaunchRefused. A --settings whose text uses a placeholder nobody knows yet is left for the launch."""
    merged, wheres = {}, []
    sources = [(f'{definition}: settings.native_settings', native_settings, None)] if native_settings else []
    for where, raw in arguments.settings:
        text = filled(raw, values or {})
        if text is not None:
            sources.append(read(f'{definition}: {where}', text, workspace))
    for where, settings, folder in sources:
        shape(where, settings)
        for key in settings.get('env', {}):
            if managed_environment(key, storage=storage):
                raise LaunchRefused(f'{where}: env cannot set {key}. Remove it and let mv2 set or clear it')
            if key in unset:
                raise LaunchRefused(f'{where}: env sets {key}, and settings.unset_env removes it. Keep one')
        try:
            merged = merge_native_settings(merged, rooted(where, settings, folder), additive=Additive(PERSON_LISTS))
        except LaunchRefused as error:
            raise LaunchRefused(f'{error}' if str(definition) in str(error) else f'{where}: {error}') from None
        wheres.append(where)
    return merged, tuple(wheres)


def no_connection(settings, where):
    """Why these settings keep mv2's live connection from working, one sentence part each."""
    found = []
    if settings.get('crossSessionInbound', 'accept') != 'accept':
        found.append(f'{where}: crossSessionInbound does not accept messages')
    if settings.get('disableAllHooks') is True:
        found.append(f'{where}: disableAllHooks turns off the multiverse mod')
    for name, value in settings.get('enabledPlugins', {}).items():
        if name.partition('@')[0] == MOD_NAME and value is False:
            found.append(f'{where}: enabledPlugins turns off the multiverse mod')
    for key in SWITCHES:
        if on(settings.get('env', {}).get(key, '')):
            found.append(f'{where}: env.{key} turns off the multiverse mod')
    return found


def turned_off_by_files(settings, home, workspace, sources=None):
    """Why Claude's own settings files keep the multiverse mod from running, one sentence part each."""
    off = in_force(settings, home, workspace, sources) or {'hooks_off': False, 'plugins': {}}
    found = [(off['by']['hooks_off'], 'disableAllHooks')] if off['hooks_off'] is True else []
    found += [(off['by'][('plugins', name)], 'enabledPlugins') for name, value in off['plugins'].items()
              if name.partition('@')[0] == MOD_NAME and value is False]
    return [f'{where}: {key} turns off the multiverse mod' for where, key in found if where != OWN]


# ---- a person's sandbox, and what a plugin may add to it

def layer(below, above):
    """Two settings objects as Claude layers its sources: objects merge, lists add up, the one above wins."""
    merged = dict(below)
    for key, value in above.items():
        old = merged.get(key)
        if isinstance(old, dict) and isinstance(value, dict):
            merged[key] = layer(old, value)
        elif isinstance(old, list) and isinstance(value, list):
            merged[key] = old + value
        else:
            merged[key] = value
    return merged


def managed_settings_files():
    """Claude's managed settings on this machine: the person's administrator set them."""
    base = Path('/Library/Application Support/ClaudeCode') if sys.platform == 'darwin' else Path('/etc/claude-code')
    try:
        extra = sorted((base / 'managed-settings.d').glob('*.json'))
    except OSError:
        extra = []
    return [base / 'managed-settings.json', *extra]


def text(path, encoding='utf-8'):
    """A regular file's text, also through a link. A pipe there is never waited on: it can't be read, as a folder can't."""
    with io.TextIOWrapper(open_regular(path), encoding=encoding) as stream:
        return stream.read()


def _text(path):
    try:
        return text(path)
    except UnicodeDecodeError:
        raise ValueError(str(path)) from None


def local_root(workspace):
    """The folder whose `.claude/settings.local.json` Claude reads beside the workspace's own, or None for none.

    It is the top of the repository, and in a worktree the main checkout's (run on 2.1.334; a submodule counts as its own
    repository, and a bare repository's worktree has the folder beside the common Git directory only when that is named
    `.git`). Not outside a repository, for a home folder, or for files of another user (Claude's docs). Raises
    ValueError or OSError when it can't be told."""
    workspace = Path(os.path.realpath(workspace))
    top = next((folder for folder in (workspace, *workspace.parents) if os.path.lexists(folder / '.git')), None)
    if top is None:
        return None
    root, link = top, top / '.git'
    if link.is_file():
        words = _text(link).partition('gitdir:')
        if not words[1]:
            raise ValueError(str(link))
        folder = top / words[2].strip()
        if (folder / 'commondir').exists():
            common = Path(os.path.realpath(folder / _text(folder / 'commondir').strip()))
            if common.name != '.git':
                return None  # a bare repository's, with nothing beside it that Claude reads
            root = common.parent
    if root == Path(os.path.realpath(os.path.expanduser('~'))):
        return None
    for path in (root, root / '.git', root / '.claude'):
        if os.path.lexists(path) and os.lstat(path).st_uid != os.getuid():
            return None
    return root if root != workspace else None


def settings_files(home, workspace, sources=None):
    """Claude's own settings files that this launch reads, the weakest first; managed ones come after `--settings`.
    Raises ValueError or OSError when they can't be told."""
    chosen = set(sources.split(',')) if sources is not None else {'user', 'project', 'local'}
    found = [('user', Path(home) / 'settings.json'), ('project', Path(workspace) / '.claude/settings.json'),
             ('local', Path(workspace) / '.claude/settings.local.json')]
    root = local_root(workspace) if 'local' in chosen else None
    if root is not None:  # it wins over the workspace's
        found.append(('local', root / '.claude/settings.local.json'))
    return [path for name, path in found if name in chosen]


def unreadable(home, workspace, sources=None):
    """The first of Claude's settings files, or the `.git` file above the workspace, that can't be read, or None."""
    try:
        files = settings_files(home, workspace, sources)
    except (OSError, ValueError) as error:
        return getattr(error, 'filename', None) or str(error)
    for path in (*files, *managed_settings_files()):
        try:
            content = json.loads(text(path, 'utf-8-sig'))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            return str(path)
        if not isinstance(content, dict) or any(not isinstance(content.get(key, {}), dict) for key in ('env', 'enabledPlugins')):
            return str(path)
    return None


OWN = "the harness's own Claude settings"


def in_force(settings, home, workspace, sources=None):
    """What may switch a plugin off in spite of `--settings`, as Claude combines its files, or None when a file can't be
    read: {'hooks_off', 'plugins', 'env', 'managed', 'managed_only'}. Run on 2.1.334, except for the managed file, where
    Claude's docs say that it wins and what its `allowManaged...Only` keys do."""
    found = {'hooks_off': False, 'managed_only': False, 'plugins': {}, 'env': {}, 'managed': [], 'by': {}}
    try:
        files = [(path, False) for path in settings_files(home, workspace, sources)]
        for path, managed in (*files, (None, False), *((path, True) for path in managed_settings_files())):
            try:
                content = settings if path is None else json.loads(text(path, 'utf-8-sig'))
            except FileNotFoundError:
                continue
            if not isinstance(content, dict):
                return None
            where = str(path or OWN)
            if 'disableAllHooks' in content:
                found['hooks_off'], found['by']['hooks_off'] = content['disableAllHooks'], where
            for key, name in (('plugins', 'enabledPlugins'), ('env', 'env')):
                if not isinstance(content.get(name, {}), dict):
                    return None
                found[key].update(content.get(name, {}))
                found['by'].update(((key, item), where) for item in content.get(name, {}))
            if managed:
                found['managed'].append(content)
                found['managed_only'] = found['managed_only'] or _managed_only(content)
    except (OSError, ValueError, RecursionError):
        return None
    return found


def _managed_only(content):
    return isinstance(content, dict) and any(
        value is True if MANAGED_ONLY.fullmatch(key) else _managed_only(value) for key, value in content.items())


def person_policy(settings, home, workspace, sources=None):
    """The sandbox and permissions in force before any plugin: Claude's own settings files, this launch's, then managed.

    Returns None when a file that may hold a sandbox cannot be read."""
    def layered(found, path):
        try:
            content = json.loads(text(path, 'utf-8-sig'))
        except FileNotFoundError:
            return found
        if not isinstance(content, dict):
            return found
        return layer(found, {key: content[key] for key in ('sandbox', 'permissions') if isinstance(content.get(key), dict)})

    explicit = {key: settings[key] for key in ('sandbox', 'permissions') if key in settings}
    result = {}
    try:
        for path in settings_files(home, workspace, sources):
            result = layered(result, path)
        result = layer(result, explicit)
        for path in managed_settings_files():  # Claude's managed settings win over the launch's
            result = layered(result, path)
    except (OSError, ValueError, RecursionError):
        return None
    sandbox = result.get('sandbox') or {}
    supplied = sandbox.get('enabled') is True or bool(explicit.get('sandbox')) and sandbox.get('enabled') is not False
    return {**result, 'supplied': supplied}


# Switches that open something when on, and nothing when off.
OPENERS = ('enableWeakerNestedSandbox', 'enableWeakerNetworkIsolation', 'allowAppleEvents', 'autoAllowBashIfSandboxed',
           'allowNestedUserNamespaces', 'allowNewRepositories', 'filesystem.disabled', 'filesystem.allowGitConfig',
           'network.allowAllUnixSockets', 'network.allowLocalBinding')
TIGHTER = {('allowUnsandboxedCommands',): False, ('failIfUnavailable',): True, ('network', 'strictAllowlist'): True,
           ('network', 'allowManagedDomainsOnly'): True, ('filesystem', 'allowManagedReadPathsOnly'): True,
           ('credentials', 'preset'): 'standard', **{tuple(key.split('.')): False for key in OPENERS}}
DENIES = (('filesystem', 'denyRead'), ('filesystem', 'denyWrite'), ('network', 'deniedDomains'))
# Each entry denies or masks a credential, by what names it. A masked file can make the rest of its hidden folder
# readable (Claude's docs).
CREDENTIALS = {('credentials', 'files'): 'path', ('credentials', 'envVars'): 'name'}


def takes_back(settings):
    """The first permission list with a rule whose pattern starts with "!", which in a pattern list undoes others."""
    for key in ('deny', 'ask'):
        for rule in (settings.get('permissions') or {}).get(key, ()):
            if rule.partition('(')[2].lstrip().startswith('!'):
                return f'permissions.{key}'
    return None


def _denies(entry):
    """Whether an entry of a list of denials only denies: one starting with "!" may undo another."""
    return isinstance(entry, str) and not entry.lstrip().startswith('!')


def _sandbox_keys(offer, policy):
    """The sandbox keys of a plugin's settings that are not proved to keep or tighten the sandbox in `policy`."""
    found = []

    def walk(value, base, path):
        for key, item in value.items():
            here = (*path, key)
            old = base.get(key) if isinstance(base, dict) else None
            if isinstance(item, dict):
                walk(item, old or {}, here)
            elif item == old or here in TIGHTER and (type(item), item) == (type(TIGHTER[here]), TIGHTER[here]):
                continue
            elif here in DENIES and isinstance(item, list) and all(map(_denies, item)):
                continue
            elif here in CREDENTIALS and isinstance(item, list) and all(
                    isinstance(entry, dict) and entry.get('mode') == 'deny' and _denies(entry.get(CREDENTIALS[here])) for entry in item):
                continue
            elif isinstance(item, list) and isinstance(old, list) and all(entry in old for entry in item):
                continue
            else:
                found.append('.'.join(('sandbox', *here)))

    walk(offer.get('sandbox') or {}, policy.get('sandbox') or {}, ())
    return found


def widening(offer, policy):
    """The first key of a plugin's settings that is not proved to keep or tighten a sandbox, or None. For a person's
    sandbox that can't be read; `opens` is for one that is known."""
    for key in _sandbox_keys(offer, policy):
        return key
    mine = policy.get('permissions') or {}
    for key, value in (offer.get('permissions') or {}).items():
        if key in ('deny', 'ask') or value == mine.get(key) or key == 'disableBypassPermissionsMode':
            continue
        if isinstance(value, list) and isinstance(mine.get(key), list) and all(entry in mine[key] for entry in value):
            continue
        if value not in ([], {}):
            return f'permissions.{key}'
    return None


# What keeps a sandbox closed, by Claude's docs and runs (docs/design/harness-adapters.md). Anything else may open one, now
# or in a later Claude. A rule for a shell command isn't here: in a terminal it also approves one that asks to leave. Nor
# is one for a tool that edits files, or a mode that lets them: those tools run outside the sandbox, and would write
# without asking, wherever leaving is forbidden too.
HOLDING_RULE = re.compile(r'Read(\(.+\))?|WebFetch|WebSearch|mcp__[\w-]+', re.DOTALL)
HOLDING_MODES = ('default', 'dontAsk')
# Also where leaving the sandbox is forbidden.
SHELL_RULE = re.compile(r'(Bash|PowerShell|Monitor)(\(.+\))?', re.DOTALL)
STRICT_RULE = re.compile(f'{HOLDING_RULE.pattern}|{SHELL_RULE.pattern}', re.DOTALL)


def opens(offer, policy):
    """The keys of a plugin's settings that may open the sandbox in `policy`, which the person or another plugin set: all
    but what is known to keep it closed."""
    return list(dict.fromkeys(key for key, _ in opening(offer, policy)))


def opening(offer, policy):
    """opens(), as (key, what to call it), with a name for each rule or mode."""
    sandbox = policy.get('sandbox') or {}
    found = [(key, key) for key in _sandbox_keys(offer, policy)
             # leaving the sandbox is allowed unless somebody forbids it, and turning one on opens nothing
             if not (key == 'sandbox.allowUnsandboxedCommands' and 'allowUnsandboxedCommands' not in sandbox)
             and not (key == 'sandbox.enabled' and offer['sandbox']['enabled'] is True)]
    mine, theirs = policy.get('permissions') or {}, offer.get('permissions') or {}
    strict = sandbox.get('allowUnsandboxedCommands') is False
    rule = STRICT_RULE if strict else HOLDING_RULE
    for key, value in theirs.items():
        if key in ('deny', 'ask', 'disableBypassPermissionsMode') or value == mine.get(key) or value in ([], {}):
            continue
        name = f'permissions.{key}'
        if key in ('allow', 'additionalDirectories') and isinstance(value, list):
            entries = [entry for entry in value if not (entry in mine.get(key, ()) or key == 'allow' and isinstance(entry, str)
                                                        and rule.fullmatch(entry))]
        else:
            entries = [] if key == 'defaultMode' and value in HOLDING_MODES else [value]
        found += [(name, f'{name}: {entry}' if key in ('allow', 'defaultMode') and isinstance(entry, str)
                   and entry.isprintable() and len(entry) <= 100 else name) for entry in entries]
    return found


# ---- Claude's own check, on a copy, with no model call

FORMAT = 1  # raise when what is sent, read or required changes
SECONDS = 30  # all of one launch's checks together
KEPT_PROOFS = 256
SINCE = (2, 1, 169)  # --safe-mode
OLD = f'it is too old: update it to {".".join(map(str, SINCE))} or newer'
REQUEST = '{"type":"control_request","request_id":"mv2","request":{"subtype":"initialize"}}\n'
SKIPPED = re.compile(r'Invalid setting skipped[^\n]*?(?:--settings \([^)]*\)|/mv2-checked\.json): ([A-Za-z0-9_.\-]+)')
UNKNOWN, LATE, EMPTY_HOME = "Claude could not check them", 'it ran out of time', 'in an empty home folder'
# Hook events that only watch, start or stop something. Any other, and one this mv2 doesn't know, may block or change
# what the agent does, so a plugin's hook there counts as a limit (2.1.347's events). Stop, SubagentStop and PreCompact
# hooks can hold something up, too; counting them as no limit is a choice, so that a plugin like compaction still starts.
WATCHING = frozenset((
    'SessionStart', 'SessionEnd', 'Setup', 'Notification', 'Stop', 'StopFailure', 'SubagentStart', 'SubagentStop',
    'PreCompact', 'PostCompact', 'PostModelSwitch', 'InstructionsLoaded', 'CwdChanged', 'FileChanged', 'DirectoryAdded',
    'MessageDisplay', 'WorktreeRemove', 'Interrupt'))
LOOKS = ('statusLine', 'outputStyle')


def limit(settings, *, any_hook=False):
    """The first key here that may limit the agent or protect something, or None. What isn't known counts as one.

    Only limits in `--settings` matter: one bad value can take those away, and Claude keeps the rules in its own
    settings files (2.1.334). `any_hook`: every hook counts, as a person's does."""
    for key, value in settings.items():
        if key == 'permissions' and isinstance(value, dict):
            found = [f'permissions.{name}' for name, item in value.items()
                     if name not in ('allow', 'additionalDirectories') and item not in ([], {}, None)]
        elif key == 'hooks' and isinstance(value, dict):
            found = [f'hooks.{event}' for event, entries in value.items() if entries and (any_hook or event not in WATCHING)]
        else:
            found = [key] if key not in LOOKS and value not in ([], {}, None) else []
        if found:
            return found[0]
    return None


def unanswered(reason):
    """What kept Claude from answering the check, or None when `reason` is its answer."""
    return reason[len(UNKNOWN):].strip(' ()') if reason and reason.startswith(UNKNOWN) else None


def verdict(prove, settings, without=None):
    """Claude's answer about these settings, as (reason or None, None), or why the check could not finish, as (None, why).

    A crash is tried once more. It is an answer about the plugins in these settings only when Claude crashes both times
    with them, and takes the settings `without` them. One crash never is, nor is a check that runs out of time."""
    try:
        reason = prove(settings)
        if crashed(reason):
            reason = prove(settings, again=True)
        why = unanswered(reason)
        if crashed(reason) and without is not None and prove(without) is None:
            return f'Claude fails with its settings ({why}) and works without them', None
    except TimedOut:
        return None, LATE
    return (None, why) if why else (reason, None)


def crashed(reason):
    return bool(unanswered(reason)) and EMPTY_HOME in reason


def unproved(what, why, who, key):
    return (f'Claude could not check the settings of {what} ({why}), and {who} sets {key}, which a bad value could take '
            f'away{advice(why)}')


def advice(reason):
    """What to try, to follow a reason, when a check could not finish."""
    if reason == LATE:
        return '. Try again'
    if EMPTY_HOME in reason:
        return '. If a script starts Claude, it may need your home folder: set settings.executable to Claude itself'
    if OLD in reason or reason.startswith('Claude '):  # it says what to do, or is Claude's own answer
        return ''
    return '. Try again. If it happens again, check that settings.executable is Claude Code'


class Budget:
    """The time one launch may spend on Claude's checks. It runs only while one does."""
    def __init__(self, seconds=None):
        self.left = SECONDS if seconds is None else seconds

    def run(self, work):
        began = time.monotonic()
        try:
            return work(self.left)
        finally:
            self.left -= time.monotonic() - began


class TimedOut(Exception):
    pass



def proofs():
    return Path.home() / '.multiverse' / 'cache' / 'claude-settings'


PROOF = re.compile('[0-9a-f]{64}')


@contextlib.contextmanager
def _folder(create=False):
    """The proofs' folder, opened inside ~/.multiverse and never through a link there. Raises OSError.

    ~/.multiverse itself may be a link: a person may keep all of mv2's files elsewhere."""
    opened = []
    try:
        base = proofs().parent.parent
        if create:
            base.mkdir(parents=True, exist_ok=True)
        opened.append(os.open(base, os.O_RDONLY | os.O_DIRECTORY))
        for name in ('cache', 'claude-settings'):
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, 0o700, dir_fd=opened[-1])
            opened.append(os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=opened[-1]))
        yield opened[-1]
    finally:
        for descriptor in opened:
            os.close(descriptor)


def _proof(folder, name):
    """A proof's facts, or None for anything else: only an empty file of this user's, named after a hash, is one."""
    if not PROOF.fullmatch(name):
        return None
    try:
        facts = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except OSError:
        return None
    return facts if stat.S_ISREG(facts.st_mode) and facts.st_uid == os.getuid() and facts.st_size == 0 else None


def _file_facts(path):
    try:
        facts = os.stat(path)
        return [str(path), facts.st_mtime_ns, facts.st_size]
    except OSError:
        return [str(path), None, None]


def fingerprint(executable, version, settings):
    """What a proof is for: this Claude, these settings, and what else on the machine Claude checks them against."""
    path = os.path.realpath(executable)
    key = [FORMAT, sys.platform, _file_facts(path), list(version), settings,
           [_file_facts(item) for item in managed_settings_files()]]
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()


def proved(key):
    try:
        with _folder() as folder:
            return _proof(folder, key) is not None
    except OSError:
        return False


def keep(key):
    """Remember a proof: an empty file named after it. One that cannot be kept only costs the next launch a check."""
    try:
        with _folder(create=True) as folder:
            os.close(os.open(key, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=folder))
            found = [(facts.st_mtime_ns, name) for name in os.listdir(folder) if (facts := _proof(folder, name))]
            for _, name in sorted(found)[:-KEPT_PROOFS]:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=folder)
    except OSError:
        pass


def _ask(path, settings, seconds):
    """Claude's answer to loading these settings in an empty home: (exit code, its reply, debug log, errors).

    --safe-mode and no setting sources keep the person's hooks, plugins and settings out, the home folder is a new
    one and the environment nearly empty, so nothing of theirs is run, read or written. No model is asked."""
    copy = {name: value for name, value in settings.items() if name not in (*SIGN_IN, 'env')}
    with tempfile.TemporaryDirectory(prefix='mv2-claude-') as scratch:
        home, log, given = Path(scratch) / 'home', Path(scratch) / 'debug.log', Path(scratch) / 'mv2-checked.json'
        with os.fdopen(os.open(given, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as stream:
            stream.write(json.dumps(copy))
        (home / 'work').mkdir(parents=True)
        environment = {key: os.environ[key] for key in ('PATH', 'TMPDIR', 'LANG', 'LC_ALL', 'USER', 'LOGNAME') if key in os.environ}
        environment.update(HOME=str(home), CLAUDE_CONFIG_DIR=str(home / '.claude'), DISABLE_AUTOUPDATER='1',
                           CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1')
        process = subprocess.Popen(
            [path, '-p', '--no-session-persistence', '--strict-mcp-config', '--input-format', 'stream-json',
             '--output-format', 'stream-json', '--verbose', '--debug-file', str(log), '--setting-sources', '',
             '--safe-mode', '--settings', str(given)],
            cwd=home / 'work', env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, errors='replace', start_new_session=True)
        try:
            output, errors = process.communicate(REQUEST, timeout=max(seconds, 0.01))
        except subprocess.TimeoutExpired:
            raise TimedOut from None
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)  # whatever it started goes too
            except (ProcessLookupError, PermissionError):
                pass
            process.wait()
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
        try:
            debug = log.read_text(errors='replace')
        except OSError:
            debug = ''
    reply = {}
    for line in output.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get('type') == 'control_response':
            answer = row.get('response')
            reply = answer.get('response') if isinstance(answer, dict) else None
    return process.returncode, reply if isinstance(reply, dict) else {}, debug, errors


def program(name, environment, workspace):
    """The program the agent's pane will start for this name, or None."""
    environment = environment if environment and environment.get('PATH') else os.environ
    return launch_executable(name, workspace=workspace, environment=environment)


def problem(executable, settings, version_of, budget, cache=None, *, environment=None, workspace='.', again=False):
    """Why Claude would not take these settings as they are, or None. Raises TimedOut. Names keys, never values."""
    path = program(executable, environment, workspace)
    if path is None:
        return f'{UNKNOWN} ({executable} was not found)'
    version = version_of(path)
    # On Linux the programs a sandbox needs may be removed later, which no proof would show: it is checked every time.
    lasting = version is not None and not (sys.platform.startswith('linux') and _sandbox_on(settings))
    key = fingerprint(path, version, settings) if lasting else None
    cache = {} if cache is None else cache
    asked = ('claude-settings', path, json.dumps(settings, sort_keys=True))  # once per launch or doctor run
    if asked in cache and not again:
        if cache[asked] is TimedOut:
            raise TimedOut
        return cache[asked]
    if key is not None and proved(key):
        return None
    if version is not None and version < SINCE:
        return f'{UNKNOWN} ({OLD})'
    if budget.left <= 0:
        raise TimedOut
    # Claude's reply names the output style in use. One that isn't the copy's means it dropped the settings.
    marker = 'Explanatory' if settings.get('outputStyle') != 'Explanatory' else 'Learning'
    try:
        answer = budget.run(lambda left: _ask(path, {**settings, 'outputStyle': marker}, left))
    except TimedOut:
        cache[asked] = TimedOut
        raise
    except OSError as error:
        return f'{UNKNOWN} ({type(error).__name__})'
    found, final = _reading(answer, marker, _sandbox_on(settings))
    cache[asked] = found
    if found is None and final and key is not None:
        keep(key)
    return found


def _sandbox_on(settings):
    return (settings.get('sandbox') or {}).get('enabled') is True


def _reading(answer, marker, sandbox):
    """What Claude's answer says is wrong, or None."""
    code, reply, debug, errors = answer
    skipped = list(dict.fromkeys(SKIPPED.findall(debug)))
    if skipped:
        return f'Claude does not take {", ".join(skipped)}', True
    if 'unknown option' in errors:
        return f'{UNKNOWN} (it does not know an option that the check uses)', False
    if code != 0:
        return f'{UNKNOWN} (it exited with {code} {EMPTY_HOME})', False
    style = reply.get('output_style')
    if not isinstance(style, str):
        return f'{UNKNOWN} (it gave no usable answer)', False
    if style != marker:
        return 'Claude would drop all of these settings', True
    if sandbox and reply.get('sandbox_enabled') is not True:
        return 'Claude cannot turn its sandbox on here', True
    return None, True
