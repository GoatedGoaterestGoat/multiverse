"""What a person set that weakens a limit a plugin set: its sandbox, or its permission mode.

By Claude's docs and runs (docs/design/harness-adapters.md). A plugin's deny and ask rules aren't covered. Only what Claude
takes at the start counts. Names kinds and places, never values.
"""
from hashlib import sha256
import json
import os
from pathlib import Path
import re

from ..types import WeakenedLimit
from . import native_settings

# From the strictest to the loosest. One mv2 doesn't know counts as the loosest.
MODES = ('plan', 'dontAsk', 'default', 'acceptEdits', 'auto', 'bypassPermissions')
SKIP = '--dangerously-skip-permissions'
# What opens a sandbox. What a plugin adds beside one is judged more strictly (native_settings.opens): a person would be
# asked here at every start about a rule of theirs that opens nothing, such as WebSearch.
OPENING_RULE = re.compile(r'(Edit|Write|MultiEdit|NotebookEdit|WebFetch)\(.+\)', re.DOTALL)
OPENING_MODES = ('bypassPermissions', 'auto')
# What Claude ignores from a project's files: two modes, and reading again what --settings denies.
HELD = ('sandbox.filesystem.allowRead', 'permissions.defaultMode')
# Left empty or false, these open nothing. Any other key's false may be its loose value.
OFF = tuple(f'sandbox.{key}' for key in (
    'excludedCommands', 'filesystem.allowWrite', 'filesystem.allowRead', 'network.allowedDomains', 'network.allowUnixSockets',
    'network.allowMachLookup', 'network.allowAllUnixSockets', 'network.allowLocalBinding', 'enableWeakerNestedSandbox',
    'enableWeakerNetworkIsolation', 'filesystem.allowGitConfig', 'allowAppleEvents', 'autoAllowBashIfSandboxed',
    'allowNewRepositories'))
FORBID = ("Or set sandbox.allowUnsandboxedCommands to false in the plugin, or in the harness definition's native_settings. "
          'It holds even when a project says true.')


VALUES = ('--add-dir', '--permission-mode', '--allowedTools')


def _rules(text):
    """The rules in one value of --allowedTools, which commas or spaces may join, not those inside a rule's brackets."""
    return re.findall(r'[^\s,(]+(?:\([^)]*\))?', text)


def flags(words):
    """(flag, value) of the definition's flags that can weaken a limit."""
    found, flag = [], None
    for word in words:
        if word.startswith('-'):
            flag, joined, value = word.partition('=')
            if flag == SKIP or joined and flag in VALUES:
                found += [(flag, item) for item in (_rules(value) if flag == '--allowedTools' else [value])]
        elif flag in VALUES:
            found += [(flag, item) for item in (_rules(word) if flag == '--allowedTools' else [word])]
    return found


def limits(offers, *, effective, definition, where, words, place, home, files, managed, workspace='', private=None):
    """The WeakenedLimits of these offers. `effective` is all of this launch's `--settings`, `definition` the person's
    part of it and `where` its place, `words` their flags and `place` the file those are in, `files` and `managed`
    Claude's own settings files."""
    found = []
    given = flags(words)
    mode_flag, mode = next(((flag, 'bypassPermissions') for flag, _ in given if flag == SKIP), None) or next(
        ((flag, value) for flag, value in given if flag == '--permission-mode'), (None, None))
    granted = (effective.get('permissions') or {}).get('additionalDirectories', ())
    written = private and _written([workspace, *granted, *(value for flag, value in given if flag == '--add-dir')],
                                   effective, workspace, private, home)
    # Strict: Claude also ignores what opens a sandbox in a project's files. A user's own file only forbids leaving it.
    user = Path(home) / 'settings.json'
    said = _leaving(effective)
    strict, stays = said is False, said is False or said is None and _leaving(_read(user)) is False
    told = [said for said in map(_leaving, map(_read, managed)) if said is not None]
    if told:  # the managed files win, so setting it elsewhere does nothing
        strict = stays = told[-1] is False
    tip = '' if told else f' {FORBID}'

    def add(offer, what, by, keep, value):
        facts = json.dumps([offer.name, what, by, value], sort_keys=True, default=str)
        found.append(WeakenedLimit(offer.name, what, by, sha256(facts.encode()).hexdigest(), keep))

    for offer in offers:
        own = offer.claude_settings
        wanted = (own.get('permissions') or {}).get('defaultMode')
        if wanted is not None and mode is not None and rank(mode) > rank(wanted):
            add(offer, f'{mode_flag} overrides its permission mode.', f'{mode_flag} in {place}',
                f'Remove {mode_flag} from {place}.', [wanted, mode])
        if (own.get('sandbox') or {}).get('enabled') is not True:
            continue
        if written:
            add(offer, 'Commands in its sandbox can change the file that holds these settings, for the next /restart.', where,
                f'Give the agent no folder that {private} is in.', str(private))
        for value in [value for flag, value in given if flag == '--add-dir' and not within(value, granted)]:
            add(offer, 'Commands in its sandbox can write to a folder given with --add-dir.', f'--add-dir in {place}',
                f'Remove --add-dir from {place}.', value)
        if mode in OPENING_MODES and not stays:
            add(offer, f'With {mode_flag}, a command can leave its sandbox without asking.', f'{mode_flag} in {place}',
                f'Remove {mode_flag} from {place}.{tip}', mode)
        allowed = [value for flag, value in given if flag == '--allowedTools']
        if shell(allowed) and not stays:
            add(offer, f'With {shell(allowed)} in --allowedTools, a command can leave its sandbox without asking.',
                f'--allowedTools in {place}', f'Remove {shell(allowed)} from --allowedTools in {place}.{tip}', allowed)
        sources = [(where, definition, own, 'trusted')]
        for path in files:
            # With leaving forbidden, Claude ignores what opens a sandbox in a project's files.
            if path == user or not strict:
                sources.append((str(path), _read(path), effective, 'user' if path == user else 'project'))
        sources += [(str(path), _read(path), effective, 'trusted') for path in managed]
        for by, content, policy, trust in sources:
            for key in opened(content, policy, stays):
                if trust == 'project' and key in HELD or trust != 'trusted' and _scalar(policy, key):
                    continue  # Claude ignores it, or --settings wins
                forbid = not strict and (trust == 'project' or key in ('permissions.shell', 'permissions.defaultMode'))
                kind = {'permissions.allow': 'an allow rule', 'permissions.additionalDirectories': 'an extra folder',
                        'permissions.shell': shell(_value(content, 'permissions.allow'))}.get(key, key)
                saved = key in ('permissions.allow', 'permissions.shell') and by.endswith('settings.local.json')
                keep = (f'Remove {kind.removeprefix("an ")} from {by}.' + (' Claude saves "always allow" answers there.' if saved else '')
                        + (tip if forbid else ''))
                add(offer, f'Its sandbox can be opened by {kind}.', by, keep,
                    _value(content, 'permissions.allow' if key == 'permissions.shell' else key))
    return tuple(found)


def _written(folders, effective, workspace, private, home=''):
    """Whether a sandboxed command may write in the private file's folder. Claude's docs start a relative sandbox path
    at the project's root for a project's settings and at Claude's home for the user's, and don't say for a
    --settings file, so it counts from each of those and from the file's own folder."""
    paths = [os.path.join(workspace, os.path.expanduser(folder)) for folder in folders]
    paths += [os.path.join(place, os.path.expanduser(path)) for path in _value(effective, 'sandbox.filesystem.allowWrite') or ()
              for place in (private, workspace, home) if place]
    for rule in _value(effective, 'permissions.allow') or ():  # Claude gives its sandbox these too
        if found := re.fullmatch(r'(?:Edit|Write|MultiEdit|NotebookEdit)(?:\((.*)\))?', str(rule), re.DOTALL):
            path = found[1] or '//'  # a bare rule: anywhere
            # // is the whole path; / starts in the settings file's folder or the working one, whichever Claude means
            paths += [path[1:]] if path.startswith('//') else [os.path.join(place, os.path.expanduser(path.lstrip('/'))) for place in (
                (private, workspace) if path.startswith('/') else (workspace,))]
    real, tops = os.path.realpath(private), (re.sub(r'(^|/)[^/]*[*?[].*', '', path, flags=re.DOTALL) or '/' for path in paths)  # above a pattern
    return any(os.path.commonpath((real, path)) in (real, path) for path in map(os.path.realpath, tops))


def within(path, granted):
    """Whether this launch grants this folder already. How Claude reads ~ and a relative path isn't known, so those match
    only the same words."""
    def inside(folder):
        real = os.path.realpath(folder)
        return os.path.commonpath((real, os.path.realpath(path))) == real

    return any(path == folder or os.path.isabs(path) and os.path.isabs(folder) and inside(folder) for folder in granted)


def shell(rules):
    """What to call these rules' shell commands, or None."""
    tools = sorted({found[1] for found in map(native_settings.SHELL_RULE.fullmatch, _texts(rules)) if found})
    return f'allow rules for {" and ".join(tools)} commands' if tools else None


def _texts(rules):
    return [rule.strip() for rule in rules or () if isinstance(rule, str)]


def _leaving(content):
    return (content.get('sandbox') or {}).get('allowUnsandboxedCommands')


def opened(content, policy, stays):
    """The keys of these settings that open the sandbox in `policy`. permissions.shell: an allow rule for a shell command."""
    mine, theirs = policy.get('permissions') or {}, content.get('permissions') or {}
    found = [key for key in native_settings.opens(content, policy) if key.startswith('sandbox.') and (_value(content, key) or key not in OFF)]
    rules = [rule for rule in _texts(theirs.get('allow')) if rule not in mine.get('allow', ())]
    if any(OPENING_RULE.fullmatch(rule) for rule in rules):
        found.append('permissions.allow')
    if not stays and shell(rules):
        found.append('permissions.shell')
    if any(folder not in mine.get('additionalDirectories', ()) for folder in theirs.get('additionalDirectories', ())):
        found.append('permissions.additionalDirectories')
    if theirs.get('defaultMode') in OPENING_MODES and theirs['defaultMode'] != mine.get('defaultMode') and not stays:
        found.append('permissions.defaultMode')
    return found


def rank(mode):
    return MODES.index(mode) if mode in MODES else len(MODES)


def _read(path):
    """This file's sandbox and permissions, as far as they have Claude's shape. One that can't be read proves nothing,
    and no required plugin is proved beside it."""
    try:
        content = json.loads(native_settings.text(path, 'utf-8-sig'))
    except (OSError, ValueError, RecursionError):
        return {}
    content = {key: dict(content[key]) for key in ('sandbox', 'permissions')
               if isinstance(content, dict) and isinstance(content.get(key), dict)}
    for key in ('allow', 'additionalDirectories'):
        entries = content.get('permissions', {}).get(key, [])
        if key in content.get('permissions', {}):
            content['permissions'][key] = [entry for entry in entries if isinstance(entry, str)] if isinstance(entries, list) else []
    return content


def _value(settings, key):
    for name in key.split('.'):
        settings = settings.get(name) if isinstance(settings, dict) else None
    return settings


def _scalar(settings, key):
    value = _value(settings, key)
    return value is not None and not isinstance(value, (list, dict))
