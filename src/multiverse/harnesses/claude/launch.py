"""The Claude Code flags a harness definition adds to a launch, read the way Claude reads them.

mv2 owns a few flags of every launch: which conversation it is, the agent's name, its instructions, its settings and
its live connection. A definition's `args`, `spawn_args` and `resume_args` may repeat one with the same value, and
may add text to the instructions and more settings. Anything that would change what mv2 starts is refused, by name.
Every other flag goes to Claude unchanged, in order.

The table is Claude Code 2.1.347's, with most of its hidden flags, so a value that looks like a flag is never taken for
one. A flag the table lacks is read as unknown.
"""
from dataclasses import dataclass
import os
from pathlib import Path
from string import Formatter

from ..types import LaunchRefused

# How many words a flag takes: none, exactly one, one if the next is no flag, or every word up to the next flag.
NONE, ONE, MAYBE, MANY = range(4)

ALIASES = {'-c': '--continue', '-r': '--resume', '-p': '--print', '-n': '--name', '-w': '--worktree', '-v': '--version',
           '-h': '--help', '-d': '--debug', '-d2e': '--debug-to-stderr', '--background': '--bg', '--rc': '--remote-control',
           '--allowed-tools': '--allowedTools', '--disallowed-tools': '--disallowedTools'}

# Another conversation, another place to run, or not an interactive session at all.
REFUSED = {
    '--continue': (NONE, "opens another conversation"), '--fork-session': (NONE, "moves to a new conversation"),
    '--from-pr': (MAYBE, "opens another conversation"), '--teleport': (MAYBE, "opens another conversation"),
    '--resume-session-at': (ONE, "changes the conversation"), '--resume-drops-turn': (ONE, "changes the conversation"),
    '--rewind-files': (ONE, "changes the conversation"), '--session-began-as-copy': (ONE, "changes the conversation"),
    '--attach-serve': (ONE, "attaches to another session"), '--print': (NONE, "answers once and exits"),
    '--no-session-persistence': (NONE, "does not save the conversation"), '--init-only': (NONE, "exits at once"),
    '--input-format': (ONE, "is not an interactive session"), '--sdk-url': (ONE, "is not an interactive session"),
    '--bg': (NONE, "runs in the background, outside mv2's pane"), '--desktop': (NONE, "opens another app"),
    '--cloud': (MAYBE, "runs in the cloud"), '--remote': (MAYBE, "runs in the cloud"), '--web': (NONE, "runs in the cloud"),
    '--environment': (ONE, "runs in the cloud"), '--pool': (ONE, "runs in the cloud"),
    '--worktree': (MAYBE, "runs in another folder"), '--deep-link-cwd-b64': (ONE, "runs in another folder"),
    '--inherit-permission-mode': (ONE, "carries over another session's permission mode"),
    '--tmux': (MAYBE, "runs in another terminal"), '--version': (NONE, "exits at once"), '--help': (NONE, "exits at once"),
    '--managed-settings': (ONE, "replaces mv2's settings"),
    '--managed-settings-in-initialize': (NONE, "replaces mv2's settings"),
}
# mv2 passes these itself.
MANAGED = {'--name': ONE, '--session-id': ONE, '--resume': MAYBE, '--append-system-prompt': ONE,
           '--append-system-prompt-file': ONE, '--settings': ONE, '--model': ONE, '--effort': ONE,
           '--messaging-socket-path': ONE, '--system-prompt-snapshot': ONE}
# These turn the multiverse mod off, and with it the live connection.
NO_MOD = ('--safe-mode', '--bare')
KEPT = {
    **dict.fromkeys(('--allow-account-switch', '--allow-dangerously-skip-permissions', '--ax-screen-reader', '--brief', '--chrome', '--no-chrome',
                     '--dangerously-skip-permissions', '--debug-to-stderr', '--disable-slash-commands',
                     '--enable-auth-status', '--enable-auto-mode', '--exclude-dynamic-system-prompt-sections',
                     '--forward-subagent-text', '--ide', '--include-hook-events', '--include-partial-messages', '--init',
                     '--interview', '--maintenance', '--plan-mode-required', '--replay-user-messages', '--restricted',
                     '--self-hosted-runner-wizard', '--stand-in-rules-from-checkout', '--strict-mcp-config',
                     '--verbose', *NO_MOD), NONE),
    **dict.fromkeys(('--debug', '--prompt-suggestions', '--remote-control'), MAYBE),
    **dict.fromkeys(('--add-dir', '--allowedTools', '--betas', '--channels', '--checkout-stand-in',
                     '--dangerously-load-development-channels',
                     '--disallowedTools', '--file', '--mcp-config', '--tools'), MANY),
    **dict.fromkeys(('--advisor', '--agent', '--agent-color', '--agent-id', '--agent-name', '--agent-type', '--agents',
                     '--append-subagent-system-prompt', '--append-subagent-system-prompt-file', '--autocompact',
                     '--debug-file', '--fallback-model', '--fast-mode', '--forward-home-settings', '--instruction-dirs',
                     '--json-schema', '--max-budget-usd', '--max-thinking-tokens', '--max-turns', '--output-format',
                     '--parent-session-id', '--permission-mode', '--permission-prompt-tool', '--permission-prompts',
                     '--plan-mode-instructions', '--plugin-dir', '--plugin-dir-no-mcp', '--plugin-url', '--prefill',
                     '--project-config-root', '--remote-control-session-name-prefix', '--setting-sources',
                     '--system-prompt', '--system-prompt-file', '--task-budget', '--team-name', '--teammate-mode',
                     '--thinking', '--thinking-display', '--workload'), ONE),
}
TAKES = {**{flag: takes for flag, (takes, _) in REFUSED.items()}, **MANAGED, **KEPT}


@dataclass(frozen=True)
class Arguments:
    """What a definition adds to one kind of launch."""
    extra: tuple = ()           # for Claude as they are, placeholders not filled in yet
    settings: tuple = ()        # (where, text) of each --settings
    appends: tuple = ()         # text added to the instructions
    append_files: tuple = ()    # files added to the instructions
    models: tuple = ()          # (where, name) of each --model
    effort: str | None = None
    snapshot: str | None = None
    socket: tuple | None = None  # (where, text) of a --messaging-socket-path that isn't mv2's
    sources: str | None = None   # --setting-sources
    no_mod: tuple = ()           # why the mod cannot run, one sentence part each
    unknown_last: bool = False   # the last word is a flag mv2 does not know, which may take the next word


def filled(text, values):
    """`text` with its placeholders filled in, or None when one is not known here (mv2 doctor has no agent)."""
    try:
        fields = [field for _, field, _, _ in Formatter().parse(text) if field is not None]
        if any(field not in values for field in fields):
            return None
        return text.format_map(values)
    except (ValueError, KeyError, IndexError, AttributeError):
        return None


def local_path(text, workspace):
    """A file a flag names, as Claude finds it: from the folder it runs in."""
    return Path(os.path.abspath(Path(workspace) / text))


def arguments(sources, mode, definition, *, values=None, effort=None):
    """The definition's own arguments for a spawn or a resume. Raises LaunchRefused.

    `values` are the launch's placeholders, as far as known: what cannot be compared yet is left for the launch.
    `effort` is what this launch already uses.
    """
    values = values or {}
    words = [*((word, 'settings.args') for word in sources.args),
             *((word, f'settings.{mode}_args') for word in sources.mode_args)]
    found = {'extra': [], 'settings': [], 'appends': [], 'append_files': [], 'no_mod': [], 'models': []}
    single = {}
    unknown_last, at = False, 0

    def refuse(reason):
        raise LaunchRefused(f'{definition}: {where}: {reason}')

    def value_of(word):
        text = filled(word, values)
        if text is None and 'control_socket' in values:  # a real launch knows them all
            refuse(f'{flag} uses a placeholder mv2 does not know')
        return text

    def once(name, text):
        """One value of a flag that may be given only once."""
        if text is not None and single.setdefault(name, text) != text:
            refuse(f'{flag} is given twice with different values. Keep one')

    while at < len(words):
        word, where = words[at]
        at += 1
        unknown_last = False
        if word == '--' or not word.startswith('-') or word == '-':
            refuse("remove the word that is not an option. Use mv2 spawn --task for a first message, or send the agent "
                   "a message" if not word.startswith('{') else
                   f'a placeholder ({word}) can only be the value of an option. Remove it')
        flag, joined, rest = word.partition('=') if word.startswith('--') else (word, '', '')
        if word.startswith('-') and not word.startswith('--') and word not in ALIASES:
            # Claude reads -nNAME as -n NAME, and -pc as -p -c: every short option without a value is refused below.
            first = ALIASES.get(word[:2])
            if first is None:
                refuse(f'remove {word}: mv2 does not know this short option. Write its long name')
            flag, joined, rest = first, '=', word[2:]
        flag = ALIASES.get(flag, flag)
        if '{' in flag or '}' in flag:
            refuse('write the name of an option out. A placeholder can only be its value')
        if flag in REFUSED:
            refuse(f'remove {flag}: it {REFUSED[flag][1]}, and mv2 keeps this agent in its own conversation and pane')
        takes = TAKES.get(flag)
        if takes is None:
            # A newer Claude's flag. It stays as it is unless it could swallow a word that matters.
            if not joined and at < len(words):
                following = words[at][0]
                name = ALIASES.get(following.partition('=')[0], following.partition('=')[0])
                if name in MANAGED or name in REFUSED or name in NO_MOD:
                    refuse(f'mv2 cannot tell whether {flag} takes {following} as its value. Move {following} in front of it')
                if not following.startswith('-'):
                    refuse(f'mv2 does not know {flag}. Write it as {flag}={following}')
            found['extra'].append(word)
            unknown_last = not joined
            continue
        if joined and takes == NONE:
            refuse(f'{flag} takes no value. Write it without one')
        given = []
        if joined:
            given = [rest]
        elif takes == ONE:
            if at >= len(words):
                refuse(f'{flag} needs a value')
            given = [words[at][0]]
            at += 1
        elif takes in (MAYBE, MANY):
            while at < len(words) and not words[at][0].startswith('-'):
                given.append(words[at][0])
                at += 1
                if takes == MAYBE:
                    break
        texts = [value_of(item) for item in given]
        for item, text in zip(given, texts):
            shown = item if text is None else text
            name = shown.partition('=')[0]
            if not joined and (shown == '--' or ALIASES.get(name, name) in TAKES and shown.startswith('-')):
                refuse(f'the value of {flag} looks like the option {name}. Write it as {flag}=VALUE')
            if not joined and takes in (MAYBE, MANY) and shown.startswith('-'):
                refuse(f'a value of {flag} starts with a dash. Write it as {flag}=VALUE')
        text = texts[0] if texts else None

        if flag == '--name':
            if 'name' in values and text != values['name']:
                refuse('remove --name: mv2 names the agent')
        elif flag in ('--session-id', '--resume'):
            own = '--session-id' if mode == 'spawn' else '--resume'
            known = values.get('session_id')
            if flag != own or not given or known and text != known:
                refuse(f'remove {flag}: mv2 chooses the conversation')
        elif flag == '--model':
            if given == ['{model}'] and not text:
                continue
            if text == '':
                refuse('--model needs a model name')
            if text is not None:
                found['models'].append((where, text))
        elif flag == '--effort':
            once('effort', text)
            if text is not None and effort not in (None, text):
                refuse(f'--effort {text} differs from the effort of this launch ({effort}). Remove one, or use mv2 set-model')
        elif flag == '--messaging-socket-path':
            if text is None or text != values.get('control_socket'):
                once('socket', given[0])
                single['socket where'] = where
        elif flag == '--settings':
            found['settings'].append((f'{where}: --settings', given[0]))
        elif flag == '--append-system-prompt':
            found['appends'].append(given[0])
        elif flag == '--append-system-prompt-file':
            if given[0] not in found['append_files']:
                found['append_files'].append(given[0])
        else:
            if flag == '--system-prompt-snapshot':
                if text not in (None, 'on', 'off'):
                    refuse('--system-prompt-snapshot is on or off')
                once('snapshot', text)
            elif flag == '--setting-sources':
                once('sources', text)
            elif flag == '--permission-mode':
                once('mode', text)
            elif flag in NO_MOD:
                found['no_mod'].append(f'{where}: {flag} turns off the multiverse mod')
            found['extra'].extend([flag, *given] if not joined else [f'{flag}={rest}'])
    socket = single.get('socket')
    return Arguments(
        extra=tuple(found['extra']), settings=tuple(found['settings']), appends=tuple(found['appends']),
        append_files=tuple(found['append_files']), models=tuple(found['models']), effort=single.get('effort'),
        snapshot=single.get('snapshot'), socket=(single['socket where'], socket) if socket is not None else None,
        sources=single.get('sources'), no_mod=tuple(found['no_mod']), unknown_last=unknown_last)
