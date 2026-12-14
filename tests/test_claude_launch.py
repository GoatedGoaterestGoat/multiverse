"""What a Claude launch keeps of mv2's, the person's and plugins' flags and settings, with a stand-in for Claude."""
import contextlib
from dataclasses import replace
import functools
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from multiverse import harnesses, plugins, universe
from multiverse.harnesses.claude import FUNCTION_HOOKS, IDENTITY, MOD, launch, native_settings
from multiverse.harnesses import claude as claude_module
from multiverse.harnesses.claude import proof as claude_proof
from multiverse.harnesses.types import LaunchArguments, LaunchCheck, LaunchContext, LaunchRefused, SessionHandle
from multiverse.plugins import api, loader
from multiverse.plugins import harness as plugin_harness
from multiverse.plugins.harness import LaunchPlan, Offer
from multiverse.runtime import lifecycle
from multiverse.store import read, write
from multiverse.tools import doctor
from multiverse.tools import plugins as plugins_tool
from multiverse.universe import templates
from test_plugins import PluginTestCase

FIXTURE = Path(__file__).parent / 'fixtures/claude/secondbrain-settings.json'

# Loads --settings the way Claude 2.1.334 answers an initialize request: it drops all of them for a bad mode, skips a
# bad hooks value, and refuses to start with a bad sandbox. It writes down each call. run() gives one run's exit code,
# output and errors: the file runs it as `claude`, and in_process() runs it inside the test.
STAND_IN = '''import json, os, sys, time, traceback


def answer(words, environ, cwd):
    if '--version' in words:
        return 0, '{version} (Claude Code)\\n', ''
    def value(flag): return words[words.index(flag) + 1]
    given = value('--settings')
    with open(given) as stream:
        settings = json.load(stream)
    with open({calls!r}, 'a') as calls:
        calls.write(json.dumps({{'words': words, 'settings': settings, 'env': environ, 'cwd': cwd,
                                'modes': [oct(os.stat(path).st_mode & 0o777) for path in (given, os.path.dirname(given))]}}) + '\\n')
    time.sleep({sleep})
    if {unknown}: return 1, '', 'error: unknown option --safe-mode\\n'
    if {broken} or settings.get('statusLine', {{}}).get('crash') or "'crash'" in str(settings.get('hooks')): return 126, '', ''
    if settings.get('hooks') and settings.get('statusLine', {{}}).get('crash beside hooks'): return 126, '', ''
    once = settings.get('statusLine', {{}}).get('crash once')
    if once and not os.path.exists(once):
        open(once, 'w').close()
        return 126, '', ''
    style, log = settings['outputStyle'], ''
    skipped = 'now [ERROR] Invalid setting skipped without dialog (automated session): ' + given + ': '
    if settings.get('permissions', {{}}).get('defaultMode', 'plan') not in ('default', 'plan', 'acceptEdits', 'auto', 'dontAsk', 'bypassPermissions'):
        style, log = 'default', skipped + 'permissions.defaultMode: Invalid value "zzz"'
    if settings.get('quiet drop'): style = 'default'
    if settings.get('both a') and (settings.get('both b') or settings.get('statusLine', {{}}).get('both b')): style = 'default'
    if settings.get('hooks') and settings.get('statusLine', {{}}).get('no hooks'): style = 'default'
    if settings.get('statusLine', {{}}).get('refused') or 'refused' in str(settings.get('hooks')): style = 'default'
    if settings.get('part'): log = skipped + 'part: This field was ignored.'
    with open(value('--debug-file'), 'w') as stream:
        stream.write(log)
    if settings.get('sandbox', {{}}).get('enabled') == 'yes':
        return 1, '', 'Error: sandbox required\\n'
    return 0, json.dumps({{'type': 'control_response', 'response': {{'response': {{
        **({{}} if {silent} else {{'output_style': style}}), 'sandbox_enabled': settings.get('sandbox', {{}}).get('enabled') is True and not settings.get('no sandbox')}}}}}}) + '\\n', ''


def run(words, environ, cwd):
    try:
        return answer(words, environ, cwd)
    except Exception:  # as Python itself ends on one
        return 1, '', traceback.format_exc()
'''
CLAUDE = '#!{python}\n' + STAND_IN + '''
code, output, errors = run(sys.argv[1:], dict(os.environ), os.getcwd())
sys.stdout.write(output)
sys.stderr.write(errors)
sys.exit(code)
'''


class InProcess:
    """One run of the stand-in for the settings check, inside the test: what native_settings._ask uses of a Popen."""
    PID = 2 ** 31 - 2  # in_process() keeps this from os.killpg, so it can never stand for a real process group

    def __init__(self, run, argv, cwd, env):
        self.pid, self.returncode, self._run = self.PID, None, lambda: run(list(argv[1:]), dict(env), str(cwd))
        self.stdin, self.stdout, self.stderr = io.StringIO(), io.StringIO(), io.StringIO()

    def communicate(self, input=None, timeout=None):
        self.returncode, output, errors = self._run()
        return output, errors

    def wait(self, timeout=None):
        return self.returncode


def run_in_process(test):
    """Runs the test with the settings check's stand-in inside the test process (see ClaudeLaunchTest.in_process)."""
    @functools.wraps(test)
    def run(self):
        with self.in_process():
            return test(self)
    return run


class ClaudeLaunchTest(PluginTestCase):
    def setUp(self):
        super().setUp()
        self.definition = self.root / 'harnesses/claude/harness.json'
        self.claude = self.work / 'fake' / 'claude'
        self.claude.parent.mkdir()
        self.calls = self.work / 'calls'
        self.stand_in()
        self.agent = self.root / 'state/agents' / str(uuid4())
        self.workspace = self.work / 'workspace'
        self.workspace.mkdir()

    def stand_in(self, version='2.1.334', sleep=0, broken=False, silent=False, unknown=False):
        values = dict(version=version, calls=str(self.calls), sleep=sleep, broken=broken, silent=silent, unknown=unknown)
        self.claude.write_text(CLAUDE.format(python=sys.executable, **values))
        self.claude.chmod(0o755)
        self.source, self.sleep = STAND_IN.format(**values), sleep
        from multiverse.harnesses import claude as module
        module._versions.clear()

    @contextlib.contextmanager
    def in_process(self):
        """Runs the stand-in inside this process for the settings check's command: the three tests that use it start
        that check hundreds of times, at about 16 ms each, nearly all of it Python's own start. All of
        native_settings._ask but the exec still runs: the private file, the command line, the environment, the debug
        log and reading the reply. The tests about the process itself (its folder, environment, time limit, file
        modes) start the real stand-in."""
        self.assertEqual(self.sleep, 0, 'a stand-in that sleeps needs a real process and its time limit')
        real_popen, real_killpg, compiled, runs = subprocess.Popen, os.killpg, {}, []

        def popen(argv, *args, **kwargs):
            if argv[0] != str(self.claude) or '--safe-mode' not in argv or not os.access(argv[0], os.X_OK):
                return real_popen(argv, *args, **kwargs)
            if self.source not in compiled:  # the stand-in as stand_in() last wrote it
                exec(self.source, namespace := {})
                compiled[self.source] = namespace['run']
            runs.append(argv)
            return InProcess(compiled[self.source], argv, kwargs['cwd'], kwargs['env'])

        def killpg(pid, signal):
            if pid == InProcess.PID:
                raise ProcessLookupError(pid)  # never the test runner's own group
            return real_killpg(pid, signal)

        with patch.object(subprocess, 'Popen', popen), patch.object(os, 'killpg', killpg):
            yield
        self.assertTrue(runs, 'the settings check never ran in this process')

    def configure(self, **settings):
        write(self.definition, {'schema': 2, 'adapter': 'claude', 'settings': {'executable': str(self.claude), **settings}})
        return harnesses.load(self.root, 'claude')

    def asked(self):
        """Every time the stand-in was asked to load settings."""
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def values(self, **values):
        return {'name': 'worker', 'agent_id': str(uuid4()), 'session_id': str(uuid4()), 'bootstrap': 'BOOT\n',
                'bootstrap_json': '""', 'task': 'first task', 'agent_dir': str(self.agent), 'model': '',
                'harness_dir': str(self.definition.parent), 'session_file': '', 'bootstrap_file': '', 'task_file': '',
                'workspace': str(self.workspace), 'control_socket': str(self.work / 'inbox.sock'), **values}

    def context(self, mode='spawn', *, operation=None, model=None, effort=None, **values):
        values = self.values(**values)
        environment = {'HOME': os.environ['HOME'], 'CLAUDE_CONFIG_DIR': str(self.work / 'claude-home'),
                       **{key: f'real-{key}' for key in IDENTITY}}
        check = LaunchCheck(operation or mode, mode, self.definition, self.workspace, environment, model=model, effort=effort)
        return LaunchContext(mode, values, model, environment, effort=effort, check=check, plugin_answers={},
                             resume_prompt='wake text' if operation == 'wake' else None,
                             bootstrap_for=lambda omitted: 'BOOT' + ''.join(f' without {name}' for name in sorted(omitted)) + '\n')

    def run_one(self, adapter, mode='spawn', operation=None, **options):
        context = self.context(mode, operation=operation, **options)
        if mode == 'spawn':
            return adapter.spawn(context)
        session = SessionHandle(context.values['agent_id'], 'claude', str(self.workspace),
                                native_id=context.values['session_id'])
        with patch('multiverse.harnesses.claude.fresh_start', return_value=None):
            return adapter.resume(session, context)

    def refused(self, adapter, names, *words, mode='spawn', operation=None, **options):
        """The launch is refused for these plugins and no other."""
        with self.assertRaises(plugin_harness.BrokenPlugins) as found:
            self.run_one(adapter, mode, operation, **options)
        error = found.exception
        self.assertEqual(sorted({*error.broken, *(name for group, _ in error.clashes for name in group)}), sorted(names), str(error))
        for word in (*words, *(f'plugins disable {name}' for name in names)):
            self.assertIn(word, str(error))

    @staticmethod
    def settings_of(command):
        argv = list(command.argv)
        assert argv.count('--settings') == 1, argv
        return json.loads(argv[argv.index('--settings') + 1])

    @staticmethod
    def value(command, flag):
        argv = list(command.argv)
        return argv[argv.index(flag) + 1]

    def test_what_mv2_starts_never_depends_on_the_order_of_flags(self):
        """Claude keeps the last of a repeated flag, so the same definition used to lose mv2's instructions at spawn
        and the person's at resume; a break goes unnoticed, since the agent starts either way."""
        (self.workspace / 'rules.md').write_text('FILE RULES')
        (self.workspace / 'more.md').write_text('MORE RULES')
        for policy in (None, True, False):
            settings = {} if policy is None else {'inbox_bridge': policy}
            for mode, operation in (('spawn', None), ('resume', None), ('resume', 'wake')):
                with self.subTest('instructions add up', policy=policy, mode=mode, operation=operation):
                    adapter = self.configure(args=['--append-system-prompt', 'MINE {name}', '--verbose'],
                                             **{f'{mode}_args': ['--append-system-prompt-file', 'rules.md']}, **settings)
                    command = self.run_one(adapter, mode, operation)
                    argv = list(command.argv)
                    self.assertEqual(argv.count('--append-system-prompt'), 1)
                    self.assertEqual(self.value(command, '--append-system-prompt'), 'BOOT\n\nMINE worker')
                    # Claude adds one file beside the text; mv2 leaves that to it.
                    self.assertEqual(self.value(command, '--append-system-prompt-file'), 'rules.md')
                    self.assertIn('--verbose', argv)
                    selector = '--session-id' if mode == 'spawn' else '--resume'
                    self.assertEqual([argv.count(selector), argv.count('--name')], [1, 1])
                    if operation == 'wake' or mode == 'spawn':
                        self.assertEqual(argv[-2:], ['--', 'wake text' if operation else 'first task'])
                        self.assertLess(argv.index('--verbose'), argv.index('--'))
                with self.subTest('two files', policy=policy, mode=mode):
                    adapter = self.configure(args=['--append-system-prompt-file', 'rules.md', '--append-system-prompt-file',
                                                   'more.md', '--append-system-prompt=JOINED'], **settings)
                    command = self.run_one(adapter, mode, operation)
                    self.assertNotIn('--append-system-prompt-file', command.argv)
                    self.assertEqual(self.value(command, '--append-system-prompt'),
                                     'BOOT\n\nFILE RULES\n\nMORE RULES\n\nJOINED')
        with self.subTest('nothing added: the text is exactly the bootstrap'):
            self.assertEqual(self.value(self.run_one(self.configure()), '--append-system-prompt'), 'BOOT\n')
        with self.subTest('the same value is no conflict'):
            adapter = self.configure(args=['--name', '{name}', '--messaging-socket-path', str(self.work / 'inbox.sock'), '--model', 'haiku'],
                                     spawn_args=['--session-id={session_id}'], resume_args=['-r', '{session_id}'])
            for mode in ('spawn', 'resume'):
                command = self.run_one(adapter, mode, model='haiku')
                for flag in ('--name', '--messaging-socket-path', '--model', '--session-id' if mode == 'spawn' else '--resume'):
                    self.assertEqual(list(command.argv).count(flag), 1, (mode, flag))
                self.assertEqual(command.native_mode['mode'], 'bridge')
        with self.subTest("a flag mv2 doesn't know stays, and can swallow nothing that matters"):
            command = self.run_one(self.configure(args=['--future-flag']))
            self.assertEqual(command.argv[-4:], ('--future-flag', '--name=worker', '--', 'first task'))
            adapter = self.configure(args=['--append-system-prompt-file', 'rules.md', '--messaging-socket-path', '/x.sock',
                                           '--model', 'haiku', '--effort', 'low', '--future-flag'])
            command = self.run_one(adapter)
            self.assertEqual(command.argv[-4:], ('--future-flag', '--name=worker', '--', 'first task'))
            self.assertEqual([self.value(command, flag) for flag in ('--append-system-prompt-file', '--messaging-socket-path', '--model', '--effort')],
                             ['rules.md', '/x.sock', 'haiku', 'low'])
            self.assertIn('--future=x', self.run_one(self.configure(args=['--future=x', '--verbose'])).argv)

    def test_a_flag_that_would_change_what_mv2_starts_is_refused_by_name(self):
        """Each of these used to start the wrong conversation, no conversation, or an agent without its settings, with
        no error; the refusal must name the file, the setting and the fix, in every mode it applies to."""
        both = ('spawn', 'resume')
        cases = {
            ('--continue',): both, ('-c',): both, ('--fork-session',): both, ('--print',): both, ('-p',): both,
            ('--no-session-persistence',): both, ('--from-pr', '12'): both, ('--teleport',): both, ('--bg',): both,
            ('--cloud', 'x'): both, ('--worktree',): both, ('-w', 'x'): both, ('--tmux=classic',): both, ('--desktop',): both,
            # Hidden ones (2.1.337's source, 2.1.346): the cloud, a deep link's folder, a parent session's permission mode. With
            # `=`, since mv2 refuses any flag it doesn't know before a loose word.
            ('--pool=x',): both, ('--deep-link-cwd-b64=x',): both, ('--inherit-permission-mode=bypassPermissions',): both,
            ('--init-only',): both, ('--version',): both, ('--managed-settings', '{{}}'): both, ('--input-format', 'text'): both,
            ('--session-id', str(uuid4())): both, ('--resume', str(uuid4())): both, ('--resume',): both,
            ('--session-id', '{session_id}'): ('resume',), ('--resume', '{session_id}'): ('spawn',),
            ('--name', 'other'): both, ('-nother',): both, ('--model', 'opus'): both, ('--effort', 'low'): both,
            ('--',): both, ('hello',): both, ('{task}',): both, ('--verbose', 'hello'): both, ('--verbose=1',): both,
            ('-pc',): both, ('-Z',): both, ('{name}',): both, ('--append-system-prompt',): both,
            ('--append-system-prompt', '--'): both, ('--append-system-prompt', '--settings'): both,
            ('--model', 'haiku', '--model', 'opus'): both, ('--future', '--session-id', 'x'): both, ('--future', 'x'): both,
            ('--future', '--append-system-prompt', 'x'): both, ('--future', '--model', 'haiku'): both, ('--future', '--safe-mode'): both,
            ('--setting-sources', 'user', '--setting-sources', 'project'): both,
            ('--system-prompt-snapshot', 'maybe'): both, ('--settings', 'missing.json'): both,
        }
        for words, modes in cases.items():
            for mode in both:
                for field in ('args', f'{mode}_args'):
                    with self.subTest(words=words, mode=mode, field=field):
                        adapter = self.configure(**{field: list(words)})
                        if mode not in modes:
                            self.run_one(adapter, mode, model='haiku', effort='high')
                            continue
                        with self.assertRaises(LaunchRefused) as refused:
                            self.run_one(adapter, mode, model='haiku', effort='high')
                        self.assertTrue(str(refused.exception).startswith(f'{self.definition}: settings.{field}: '), refused.exception)
        with self.subTest("a value that only looks like a flag is a value"):
            adapter = self.configure(args=['--append-system-prompt=--continue', '--agent', 'x', '--allowedTools', 'Read', 'Edit'])
            command = self.run_one(adapter)
            self.assertTrue(self.value(command, '--append-system-prompt').endswith('\n\n--continue'))
            self.assertEqual(command.argv[command.argv.index('--allowedTools'):][:3], ('--allowedTools', 'Read', 'Edit'))
        with self.subTest('every flag mv2 passes is in the table'):
            command = self.run_one(self.configure(), 'resume', model='haiku', effort='high')
            for word in command.argv:
                if word.startswith('--') and word != '--':
                    self.assertIn(word, launch.TAKES)

    def test_a_model_or_effort_in_the_flags_is_the_launchs_own(self):
        """mv2 used to pass the flag without knowing it, so the agent's recorded model was wrong and its effort was
        never checked; a different recorded one must refuse, and the same model by another name must not."""
        cases = (  # the flags, the definition's model, asked or recorded model and effort, what the launch uses
            (['--model', 'haiku'], None, None, None, ('haiku', None)),
            (['--model=haiku', '--effort', 'high'], 'opus', None, None, ('haiku', 'high')),
            (['--effort', 'high'], 'opus', None, None, ('opus', 'high')),
            (['--effort', 'high'], None, None, None, (None, None)),  # no model to check it against: Claude's own flag
            (['--effort', 'high'], 'opus', None, 'default', 'default effort'), (['--effort', 'high'], None, None, 'default', 'default effort'),
            (['--model', 'sonnet', '--model', 'claude-sonnet-5-5'], None, None, None, ('sonnet', None)),
            (['--model', 'sonnet', '--model', 'opus'], None, None, None, 'Keep one'),
            (['--model', 'haiku'], None, 'haiku', None, ('haiku', None)),
            (['--model', 'haiku'], None, 'claude-haiku-5-5', None, ('claude-haiku-5-5', None)),  # one model, two names
            (['--model', '{model}'], 'opus', None, None, ('opus', None)),
            ([], 'opus', 'haiku', 'low', ('haiku', 'low')),
            (['--model', 'haiku'], None, 'opus', None, 'set-model'), (['--effort', 'high'], 'opus', None, 'low', 'set-model'))
        for words, default, model, effort, expected in cases:
            with self.subTest(words=words, default=default, model=model, effort=effort):
                adapter = self.configure(args=words, **({'model': default} if default else {}))
                context = self.context()
                check = replace(context.check, model=model or default, effort=None if effort == 'default' else effort,
                                values={**context.values, 'model': model or default or ''})
                select = lambda: lifecycle.select_launch_options(adapter, check, explicit_model=model, explicit_effort=effort)
                if isinstance(expected, str):
                    with self.assertRaisesRegex(LaunchRefused, expected):
                        select()
                    continue
                chosen = select()
                self.assertEqual((chosen.model, chosen.effort), expected)
                command = self.run_one(adapter, model=chosen.model, effort=chosen.effort)
                for flag, value in (('--model', chosen.model), ('--effort', chosen.effort or ('high' if '--effort' in words else None))):
                    self.assertEqual([w for w in command.argv if w.startswith(flag)], [flag] if value else [])
                    if value:
                        self.assertEqual(self.value(command, flag), value)
        with self.subTest("two names are compared on the provider Claude's settings choose"):
            # On Bedrock, sonnet is another model than the Anthropic API's, so the two no longer agree.
            bedrock = {'env': {'CLAUDE_CODE_USE_BEDROCK': '1'}}
            for native, agrees in (({}, True), (bedrock, False)):
                adapter = self.configure(args=['--model', 'sonnet'], native_settings=native)
                check = replace(self.context().check, model='claude-sonnet-5-5', values=self.values(model='claude-sonnet-5-5'))
                select = lambda: lifecycle.select_launch_options(adapter, check, explicit_model='claude-sonnet-5-5', explicit_effort=None)
                if agrees:
                    self.assertEqual(select().model, 'claude-sonnet-5-5')
                else:
                    with self.assertRaisesRegex(LaunchRefused, 'set-model'):
                        select()
            # Core checks the final model against the launch's environment, so the provider is there too.
            command = self.run_one(self.configure(native_settings=bedrock))
            self.assertEqual(command.environment['CLAUDE_CODE_USE_BEDROCK'], '1')

    def test_all_settings_reach_claude_as_one_object_in_every_kind_of_launch(self):
        """Claude keeps only the last --settings: the person's used to replace mv2's folder grant and inbox, and a
        plain launch or a resume is where a lost sandbox would not be seen."""
        (self.workspace / 'own.json').write_text(json.dumps({'permissions': {'deny': ['Read(/private/**)', 'Bash(curl:*)']},
                                                             'sandbox': {'filesystem': {'denyRead': ['keys', '~/.ssh']}}}))
        native = {'permissions': {'deny': ['WebFetch']}, 'sandbox': {'enabled': True}, 'env': {'TEAM': 'a'}}
        for policy in (None, True, False):
            for mode, operation in (('spawn', None), ('resume', None), ('resume', 'wake')):
                with self.subTest(policy=policy, mode=mode, operation=operation):
                    adapter = self.configure(native_settings=native, args=['--settings', 'own.json'],
                                             **{f'{mode}_args': ['--settings={{"permissions": {{"ask": ["Bash"]}}}}']},
                                             **({} if policy is None else {'inbox_bridge': policy}))
                    command = self.run_one(adapter, mode, operation)
                    found = self.settings_of(command)
                    self.assertNotIn('--add-dir', command.argv)
                    self.assertEqual(found['permissions'], {
                        'additionalDirectories': [str(self.agent)], 'ask': ['Bash'],
                        # A path Claude reads from the settings file's own folder is written in full.
                        'deny': ['WebFetch', f'Read(/{self.workspace}/private/**)', 'Bash(curl:*)']})
                    self.assertEqual(found['sandbox'], {'enabled': True, 'filesystem': {
                        'denyRead': [f'{self.workspace}/keys', '~/.ssh']}})
                    self.assertEqual(found.get('crossSessionInbound'), None if policy is False else 'accept')
                    # A project's settings file could set these too, and would win over the environment.
                    self.assertEqual(found['env'], {'TEAM': 'a', **{key: f'real-{key}' for key in IDENTITY}})
                    self.assertEqual(command.plugins['native_settings'],
                                     {'applied': True, 'sha256': api.native_settings_hash(native)})
        with self.subTest("the terminal's server joins them once core knows it, and nothing else changes"):
            for native in ({}, {'env': {'TEAM': 'a'}}):
                adapter = self.configure(native_settings=native)
                command = self.run_one(adapter)
                before = self.settings_of(command)
                self.assertNotIn('MV2_TMUX_SOCKET', before['env'])
                calls = len(self.asked())
                final = replace(command, argv=adapter.finalize_launch_argv(command, tmux_socket='/run/t\u00e9.sock'))
                found = self.settings_of(final)
                self.assertEqual(found.pop('env'), {**before.pop('env'), 'MV2_TMUX_SOCKET': '/run/t\u00e9.sock'})
                self.assertEqual(found, before)
                at = list(command.argv).index('--settings') + 1
                self.assertEqual((final.argv[:at], final.argv[at + 1:]), (command.argv[:at], command.argv[at + 1:]))
                self.assertEqual(len(self.asked()), calls)
            # Its room is counted before: the longest one still fits where the settings just fit.
            size = len(json.dumps(self.settings_of(self.run_one(self.configure(native_settings={'fill': ''})))))
            from multiverse.plugins import harness as plugin_harness
            with patch.object(plugin_harness, 'ARGUMENT_BYTES', size + 600):
                with self.assertRaisesRegex(LaunchRefused, 'more than the'):
                    self.run_one(self.configure(native_settings={'fill': 'x'}))
        with self.subTest('values are kept as written, braces included, and not in the launch record'):
            command = self.run_one(self.configure(native_settings={'statusLine': {'command': 'echo {name} {'}}))
            self.assertEqual(self.settings_of(command)['statusLine'], {'command': 'echo {name} {'})
            self.assertNotIn('echo', json.dumps(command.plugins))
        with self.subTest('an empty or missing key changes nothing'):
            for adapter in (self.configure(), self.configure(native_settings={})):
                self.assertNotIn('native_settings', self.run_one(adapter).plugins)
                self.assertEqual(set(self.settings_of(self.run_one(adapter))), {'crossSessionInbound', 'permissions', 'env'})

    def test_settings_claude_would_drop_without_a_word_are_refused(self):
        """Claude drops one bad rule, or every setting, without an error, so a launch used to run without the person's
        own safety rules; each is refused with the file and the key, and never with a value, which may be a secret."""
        deny = lambda *rules: {'permissions': {'deny': list(rules)}}
        cases = {
            'a number as a rule': (deny('Bash', 5), 'permissions.deny'), 'a rule left open': (deny('Bash('), 'permissions.deny'),
            'a closed rule': (deny('Bash)'), 'permissions.deny'), 'an empty rule': (deny(''), 'permissions.deny'),
            'rules as text': ({'permissions': {'deny': 'Bash'}}, 'permissions.deny'),
            'permissions as a list': ({'permissions': []}, 'permissions'), 'hooks as a number': ({'hooks': 5}, 'hooks'),
            'a folder that is no text': ({'permissions': {'additionalDirectories': [1]}}, 'additionalDirectories'),
            'a path no one can match': (deny('Read(/secret/**)'), 'permissions.deny'),
            'a sandbox path no one can match': ({'sandbox': {'filesystem': {'denyRead': ['keys']}}}, 'sandbox.filesystem.denyRead'),
            'an identity variable': ({'env': {'MV2_AGENT_ID': 'secret-value'}}, 'env cannot set MV2_AGENT_ID'),
            'the path': ({'env': {'PATH': 'secret-value'}}, 'env cannot set PATH'),
            "Claude's storage": ({'env': {'CLAUDE_CONFIG_DIR': 'secret-value'}}, 'env cannot set CLAUDE_CONFIG_DIR'),
            'a parent marker': ({'env': {'CLAUDECODE': 'secret-value'}}, 'env cannot set CLAUDECODE'),
            'a removed variable': ({'env': {'GONE': 'secret-value'}}, 'env sets GONE'),
            'an unknown inbox policy': ({'crossSessionInbound': 'secret-value'}, 'crossSessionInbound'),
            'dropped whole, named': ({'permissions': {'defaultMode': 'secret-value'}}, 'Claude does not take permissions.defaultMode'),
            'dropped whole, not named': ({'quiet drop': 'secret-value'}, 'Claude would drop all of these settings'),
            'dropped in part': ({'part': 'secret-value'}, 'Claude does not take part'),
            'a sandbox Claude refuses': ({'sandbox': {'enabled': 'yes'}}, 'Claude could not check the settings of'),
            'a sandbox that stays off': ({'sandbox': {'enabled': True}, 'no sandbox': 1}, 'Claude cannot turn its sandbox on here'),
        }
        for policy in (None, False):
            for label, (native, reason) in cases.items():
                with self.subTest(label, policy=policy):
                    adapter = self.configure(native_settings=native, unset_env=['GONE'],
                                             **({} if policy is None else {'inbox_bridge': policy}))
                    with self.assertRaises(LaunchRefused) as refused:
                        self.run_one(adapter)
                    text = str(refused.exception)
                    self.assertIn(f'{self.definition}: settings.native_settings', text)
                    self.assertIn(reason, text)
                    self.assertNotIn('secret-value', text)
        for label, words, native, reason in (
                ('two values for one setting', ['--settings', '{{"model": "a"}}'], {'model': 'b'}, 'model'),
                ('a list nobody knows how to join', ['--settings', '{{"list": [1]}}'], {'list': [2]}, 'list'),
                ('not JSON', ['--settings', '{{"a": }}'], {}, 'not valid JSON'),
                ('not an object', ['--settings', 'list.json'], {}, 'must be a JSON object'),
                ('a folder', ['--settings', '.'], {}, 'cannot be read')):
            with self.subTest(label):
                (self.workspace / 'list.json').write_text('[1]')
                with self.assertRaisesRegex(LaunchRefused, reason) as refused:
                    self.run_one(self.configure(args=words, native_settings=native))
                self.assertIn(f'{self.definition}: settings.args: --settings', str(refused.exception))
        with self.subTest('several good rules of every known form'):
            rules = ['Bash', 'Bash(git commit -m "a (b)")', 'mcp__server__*', 'Edit(//abs/**)', 'Read(~/x)', 'Read(./x)', 'WebFetch(domain:x.y)']
            self.run_one(self.configure(native_settings=deny(*rules)))

    def test_a_launch_that_cannot_connect_says_why_or_is_refused(self):
        """These turn off the mod or mv2's inbox while the agent looks connected; auto must start plain with the
        reason and keep the person's choice, and a required connection must refuse."""
        cases = {
            'safe mode': {'args': ['--safe-mode']}, 'bare': {'args': ['--bare']},
            'another inbox': {'args': ['--messaging-socket-path', '/x.sock']},
            'hooks off': {'native_settings': {'disableAllHooks': True}},
            'the mod off': {'native_settings': {'enabledPlugins': {'multiverse@inline': False}}},
            'messages held': {'native_settings': {'crossSessionInbound': 'hold'}},
            'safe mode by variable': {'env': {'CLAUDE_CODE_SAFE_MODE': '1'}},
            'bare by setting': {'native_settings': {'env': {'CLAUDE_CODE_SIMPLE': 'true'}}},
            'hooks switch': {'env': {FUNCTION_HOOKS: '0'}}, 'hooks switch removed': {'unset_env': [FUNCTION_HOOKS]},
        }
        for label, settings in cases.items():
            for mode in ('spawn', 'resume'):
                with self.subTest(label, mode=mode, policy='auto'):
                    command = self.run_one(self.configure(**settings), mode)
                    self.assertEqual(command.native_mode['mode'], 'plain')
                    self.assertIn(str(self.definition), command.native_mode['fallback_reason'])
                    self.assertIsNone(command.control_endpoint)
                    self.assertNotIn(str(MOD), command.argv)
                    for word in settings.get('args', ()):
                        self.assertIn(word, command.argv)
                    for key, value in settings.get('native_settings', {}).items():
                        self.assertEqual({k: v for k, v in self.settings_of(command)[key].items() if k in value}
                                         if isinstance(value, dict) else self.settings_of(command)[key], value)
                with self.subTest(label, mode=mode, policy='required'):
                    with self.assertRaises(LaunchRefused) as refused:
                        self.run_one(self.configure(inbox_bridge=True, **settings), mode)
                    self.assertIn(str(self.definition), str(refused.exception))
                    self.assertIn('Remove it, or set settings.inbox_bridge to false', str(refused.exception))
                with self.subTest(label, mode=mode, policy='plain'):
                    command = self.run_one(self.configure(inbox_bridge=False, **settings), mode)
                    self.assertIsNone(command.native_mode['fallback_reason'])
        with self.subTest('a switch inherited from a parent Claude is removed only where the mod must run'):
            for policy, removed in ((None, True), (False, False)):
                command = self.run_one(self.configure(**({} if policy is None else {'inbox_bridge': policy})))
                self.assertEqual('CLAUDE_CODE_SIMPLE' in command.unset_env, removed)
        with self.subTest('not a reason: a switch that is off, another plugin off, messages accepted'):
            command = self.run_one(self.configure(env={'CLAUDE_CODE_SAFE_MODE': '0'}, native_settings={
                'enabledPlugins': {'other@inline': False}, 'disableAllHooks': False, 'crossSessionInbound': 'accept'}))
            self.assertEqual(command.native_mode, {'policy': 'auto', 'mode': 'bridge', 'fallback_reason': None})

    def test_a_lost_connection_refuses_only_where_a_plugin_needs_it(self):
        """Without the connection a plugin's Claude settings and folders are gone, and the agent looks like any other.
        A person who turned the connection off, also with a flag, has chosen that and gets a note. One whose Claude is
        too old has not, and a settings file may be an agent's."""
        home, project = self.work / 'claude-home', self.workspace / '.claude'
        home.mkdir()
        project.mkdir()
        hook = {'hooks': {'PreCompact': [{'hooks': [{'type': 'command', 'command': 'guard'}]}]}}
        off = {'native_settings': {'disableAllHooks': True}}
        lost = {'an old Claude': ({}, '2.1.100', 'which the multiverse mod needs. {}update Claude Code; {}'),
                'a variable': ({'env': {'CLAUDE_CODE_SAFE_MODE': '1'}}, '2.1.334', 'CLAUDE_CODE_SAFE_MODE turns off the multiverse mod. {}remove that setting; {}'),
                'a setting': (off, '2.1.334', 'disableAllHooks turns off the multiverse mod. {}remove that setting; {}'),
                'two settings': ({**off, 'env': {'CLAUDE_CODE_SAFE_MODE': '1'}}, '2.1.334', 'turns off the multiverse mod. {}remove those settings; {}'),
                'both': (off, '2.1.200', 'turns off the multiverse mod. {}update Claude Code and remove that setting; {}')}
        # One list, of what each works alone.
        lost = {label: (settings, version, words.format('Do one of these before starting the agent: ', 'set settings.inbox_bridge to false to start '
                f'without the live connection; run mv2 -u {self.root} plugins disable helper')) for label, (settings, version, words) in lost.items()}
        for label, (settings, version, words) in lost.items():
            self.stand_in(version=version)
            for mode, operation in (('spawn', None), ('resume', None), ('resume', 'wake')):
                with self.subTest(label, mode=mode, operation=operation):
                    self.helper('helper', settings=hook, environment={'HELPER': '1'})
                    self.refused(self.configure(**settings), ['helper'], "it needs mv2's live connection", words, mode=mode, operation=operation)
                    self.helper('helper', environment={'HELPER': '1'})  # needs nothing of it
                    command = self.run_one(self.configure(**settings), mode, operation)
                    self.assertEqual((command.native_mode['mode'], command.environment['HELPER']), ('plain', '1'))
        self.stand_in()
        for path, text, words in ((home / 'settings.json', {'disableAllHooks': True}, 'disableAllHooks turns off'),
                                  (project / 'settings.json', {'disableAllHooks': True}, 'disableAllHooks turns off'),
                                  (project / 'settings.local.json', {'enabledPlugins': {'multiverse@inline': False}}, 'enabledPlugins turns off')):
            with self.subTest('a settings file', path=path.name):
                path.write_text(json.dumps(text))
                self.helper('helper', settings=hook)
                for mode, operation in (('spawn', None), ('resume', 'wake')):
                    self.refused(self.configure(), ['helper'], f'{path}: {words} the multiverse mod. Do one of these before starting the agent: remove that setting; ', mode=mode, operation=operation)
                with self.assertRaisesRegex(LaunchRefused, f'{re.escape(str(path))}: {words}'):
                    self.configure(inbox_bridge=True).validate_launch(self.context().check)
                self.helper('helper', environment={'HELPER': '1'})
                with self.assertRaisesRegex(LaunchRefused, f'{re.escape(str(path))}: {words}'):  # also without such a plugin
                    self.run_one(self.configure(inbox_bridge=True))
                command = self.run_one(self.configure())
                self.assertEqual(command.native_mode['mode'], 'plain')
                self.assertIn(str(path), command.native_mode['fallback_reason'])
                self.assertIsNone(self.run_one(self.configure(inbox_bridge=False)).native_mode['fallback_reason'])
                if 'disableAllHooks' in text:  # the definition's own settings win over these files
                    self.assertEqual(self.run_one(self.configure(native_settings={'disableAllHooks': False})).native_mode['mode'], 'bridge')
                path.unlink()
        self.helper('helper', settings=hook)
        for flags, words in ((['--safe-mode'], 'turns off the multiverse mod'), (['--bare'], 'turns off the multiverse mod'),
                             (['--messaging-socket-path', '/x.sock'], "replaces mv2's inbox")):
            for mode, key in (('spawn', 'args'), ('spawn', 'spawn_args'), ('resume', 'resume_args')):
                with self.subTest("the person's own flag: starts, with a note", flag=flags[0], key=key):
                    command = self.run_one(self.configure(**{key: flags}), mode)
                    self.assertEqual(command.native_mode['mode'], 'plain')
                    self.assertIn(flags[0], command.native_mode['fallback_reason'])
                    [note] = command.plugins['problems']
                    for part in ('plugin helper', f'{self.definition}: settings.{key}: {flags[0]} {words}'):
                        self.assertIn(part, note)
        with self.subTest('what it was turned off with, for the note'):
            for settings, words in (({'args': ['--safe-mode']}, f'{self.definition}: settings.args: --safe-mode turns off the multiverse mod'),
                                    ({'inbox_bridge': False}, f'{self.definition}: settings.inbox_bridge is false'), ({}, None),
                                    ({'native_settings': {'disableAllHooks': True}}, None)):
                with patch('multiverse.plugins.harness.plan_for', return_value=LaunchPlan()) as planned:
                    self.run_one(self.configure(**settings))
                self.assertEqual(planned.call_args.kwargs['checks'].connection_off, words)
        with self.subTest('a flag beside a settings file: still their choice'):
            self.assertEqual(self.run_one(self.configure(args=['--safe-mode'], native_settings={'disableAllHooks': True})).native_mode['mode'], 'plain')
        for version in ('2.1.100', '2.1.334', 'unknown'):
            with self.subTest('turned off by the person: starts, with a note', version=version):
                self.stand_in(version=version)
                command = self.run_one(self.configure(inbox_bridge=False))
                self.assertEqual(command.native_mode['mode'], 'plain')
                [note] = command.plugins['problems']
                for part in ('plugin helper', f'{self.definition}: settings.inbox_bridge is false'):
                    self.assertIn(part, note)
        with self.subTest('a plain launch that the person chose starts nothing to learn the version'):
            self.stand_in()
            claude_module._versions.clear()
            seen = []
            with patch('multiverse.plugins.harness.plan_for', side_effect=lambda *a, **k: seen.append(k['checks'].connected_version()) or LaunchPlan()):
                with patch.object(claude_module.subprocess, 'run', side_effect=AssertionError('asked')):
                    self.run_one(self.configure(inbox_bridge=False))
                claude_module.claude_version(str(self.claude))  # somebody else asked meanwhile
                self.run_one(self.configure(inbox_bridge=False))
            self.assertEqual(seen, [None, (2, 1, 334)])
        with self.subTest('the version is known, so a folder for another Claude does not count as needed'):
            self.stand_in(version='2.1.100')
            manifest = {'module': 'plugin', 'extends': ['launch'], 'permissions': ['harness.claude'],
                        'harnesses': {'claude': [{'dir': 'claude', 'min_version': '2.1.280'}]}}
            self.write_plugin('helper', manifest, {'plugin.py': 'def register(mv):\n    pass\n', 'claude/.claude-plugin/plugin.json': '{"name": "x"}'})
            loader.reset()
            self.assertEqual(self.run_one(self.configure()).native_mode['mode'], 'plain')

    def test_settings_that_could_hold_a_secret_are_kept_off_every_command_line(self):
        """Other users of the computer can read a command line, so a token in it is no longer a secret."""
        token = f'sk-{uuid4().hex}'
        file = self.work / 'theirs.json'
        file.write_text(json.dumps({'env': {'ANTHROPIC_AUTH_TOKEN': token}, 'apiKeyHelper': f'echo {token}'}))
        native = lambda **settings: {'native_settings': settings}
        rule = lambda text, key='allow': native(permissions={key: [text]})
        rows = [
            ('nothing', {}, False), ("SecondBrain's", {'args': ['--settings', str(FIXTURE)]}, False), ('a model', native(model='haiku'), False),
            ('a mode', native(permissions={'defaultMode': 'plan', 'additionalDirectories': ['/x']}), False),
            ('a sandbox', native(sandbox={'enabled': True, 'filesystem': {'allowWrite': ['/x']}, 'network': {'allowedDomains': ['a.example']}}), False),
            *((f'a rule: {text}', rule(text), False) for text in ('Bash', 'Read(//x/**)', 'Edit(~/x)', 'WebFetch(domain:a.example)', 'mcp__x__*', '*')),
            *((f'a rule: {text}', rule(text, key), True) for text, key in (
                ('Bash(curl -H "Authorization: t")', 'allow'), ('Bash(x)', 'deny'), ('PowerShell(x)', 'ask'), ('WebFetch(https://u:t@a.example)', 'deny'), ('Newest(x)', 'allow'))),
            ('a variable', native(env={'A': 'b'}), True), ('a sign-in helper', native(apiKeyHelper='x'), True),
            *((key, native(**{key: 'x'}), True) for key in ('otelHeadersHelper', 'awsAuthRefresh', 'newKey')),
            ('a hook', native(hooks={'Stop': [{'hooks': [{'type': 'command', 'command': 'x'}]}]}), True),
            ('a status line', native(statusLine={'type': 'command', 'command': 'x'}), True),
            *((f'sandbox: {key}', native(sandbox={'enabled': True, key: value}), True) for key, value in (
                ('excludedCommands', ['x']), ('newKey', True), ('network', {'newKey': 1}), ('filesystem', {'newKey': []}))),
            ('an object where none belongs', native(model={'apiKey': 'x'}), True),
            # Whatever is in the list of sites, keeping it private isn't mv2's job (the user, 2026-12-05).
            *((f'sites: {site}', native(sandbox={'network': {key: [site]}}), False) for key in ('allowedDomains', 'deniedDomains') for site in (
                'example.com', '*.example.com', 'http://user:pass@example.com', 'user@example.com', 'example.com?token=x', 'example.com/path', '')),
            *((f'a rule: {text}', rule(text), False) for text in ('WebFetch(domain:*.example.com)', 'WebFetch(domain:user:pass)', 'WebFetch(domain:u@example.com)')),
            ('a site that is not text', native(sandbox={'network': {'allowedDomains': [{'site': 'x'}]}}), True),
            *((f'a list with {label}', native(**{key: value}), True) for key, label, value in (
                ('availableModels', 'objects', [{'model': 'x', 'apiKey': 'y'}]), ('availableModels', 'a list', [['x']]),
                ('sandbox', 'an object', {'filesystem': {'allowWrite': [{'path': 'x'}]}}),
                ('sandbox', 'nothing', {'network': {'allowUnixSockets': [None]}}))),
            ('a list of models', native(availableModels=['haiku', 'sonnet']), False),
            ('a file with a token', {'args': ['--settings', str(file)]}, True),
            ('text with a token', {'args': ['--settings={{"env": {{"A": "b"}}}}']}, True), ('text without one', {'args': ['--settings={{"model": "haiku"}}']}, False),
        ]
        from multiverse.runtime import private_files
        run_root = self.work / 'private-run'
        run_root.mkdir(mode=0o700)
        for label, settings, private in rows:
            for bridge in (True, False):
                for mode, operation in (('spawn', None), ('resume', None), ('resume', 'wake')):
                    with self.subTest(label, bridge=bridge, mode=operation or mode):
                        adapter = self.configure(inbox_bridge=bridge, **settings)
                        with patch.object(native_settings, 'verdict', return_value=(None, None)):
                            command = self.run_one(adapter, mode, operation)
                        self.assertEqual(command.private_flag, '--settings' if private else None)
                        argv = adapter.finalize_launch_argv(command, tmux_socket='/t/sock')
                        self.assertEqual(json.loads(argv[argv.index('--settings') + 1])['env']['MV2_TMUX_SOCKET'], '/t/sock')
                        if private:
                            words, _ = private_files.keep(run_root, str(uuid4()), 'claude', replace(command, argv=argv))
                            self.assertEqual([a for a, b in zip(argv, words) if a != b], [argv[argv.index('--settings') + 1]])
                            self.assertNotIn(token, ' '.join(words))
                            self.assertEqual(Path(words[words.index('--settings') + 1]).read_text(), argv[argv.index('--settings') + 1])
        for label, settings, private in (
                ("a plugin's variable", {'env': {'DEMO_TOKEN': token}}, True),
                ("a plugin's hook, as compaction's", {'hooks': {'PreCompact': [{'hooks': [{'type': 'command', 'command': f'x {token}'}]}]}}, True),
                ("a plugin's sandbox", {'sandbox': {'enabled': True, 'filesystem': {'denyRead': ['/key']}}}, False)):
            self.helper('helper', settings=settings)
            for bridge in (True, False):  # a plain launch takes no plugin's Claude settings
                with self.subTest(label, bridge=bridge), patch.object(native_settings, 'verdict', return_value=(None, None)):
                    command = self.run_one(self.configure(inbox_bridge=bridge))
                    self.assertEqual(command.private_flag, '--settings' if private and bridge else None)
                    if bridge:  # the proof and the checks read the whole payload before core moves it to the file
                        payload = json.loads(command.argv[command.argv.index('--settings') + 1])
                        self.assertTrue(claude_proof._holds(payload, settings))
                        self.assertIn('helper', command.proved_plugins)
        self.enable('helper', on=False)
        with self.subTest('a list that mv2 refuses anyway'), self.assertRaises(LaunchRefused):
            self.run_one(self.configure(**native(permissions={'additionalDirectories': [5]})))
        with self.subTest("the settings check's own command line"):
            self.calls.unlink(missing_ok=True)
            self.run_one(self.configure(**native(hooks={'Stop': [{'hooks': [{'type': 'command', 'command': f'echo {token}'}]}]})))
            asked = self.asked()
            self.assertTrue(asked)
            for call in asked:
                self.assertNotIn(token, ' '.join(call['words']))
                self.assertEqual(call['modes'], ['0o600', '0o700'])
                self.assertFalse(Path(call['words'][call['words'].index('--settings') + 1]).exists())

    def test_a_sandbox_that_may_write_the_settings_file_is_asked_about(self):
        """A required plugin's sandbox could be changed by what it holds in, at the next /restart."""
        secret = {'env': {'TOKEN': 'sk'}}
        run = self.work / 'private-run'
        place = run / 'claude-settings'
        place.mkdir(parents=True)
        box = lambda *paths, **more: {'sandbox': {'enabled': True, 'allowUnsandboxedCommands': False, 'filesystem': {'allowWrite': list(paths)}}, **more}
        deep = self.workspace / 'a' / 'b'  # deep enough that only the workspace reaches the file's folder
        deep.mkdir(parents=True)
        rows = [
            ('nothing', box(), self.workspace, [], secret, False), ('another folder', box('/elsewhere'), self.workspace, [], secret, False),
            ('a folder beside it', box(f'{place}-2'), self.workspace, [], secret, False),
            ('no secret, so no file', box(str(run)), self.workspace, [], {}, False), ('no sandbox', {'hooks': {'PreCompact': []}}, run, [], secret, False),
            ("the plugin's own secret", box(str(run), env={'TOKEN': 'sk'}), self.workspace, [], {}, True),
            ('the workspace', box(), self.work, [], secret, True), ('the folder itself', box(str(place)), self.workspace, [], secret, True),
            ('a folder above', box(str(run)), self.workspace, [], secret, True), ('one file in it', box(f'{place}/x'), self.workspace, [], secret, True),
            ('two slashes', box(f'/{run}'), self.workspace, [], secret, True), ('a pattern', box(f'{self.work}/private-*/x'), self.workspace, [], secret, True),
            ('a relative path', box('x'), self.workspace, [], secret, True),
            # Claude's docs don't say where a relative path in a --settings file starts: each place counts.
            ('a relative path from the workspace', box(os.path.relpath(place, deep)), deep, [], secret, True),
            ("a relative path from Claude's home", box(os.path.relpath(place, self.work / 'claude-home')), deep, [], secret, True),
            ('a granted folder', box(permissions={'additionalDirectories': [str(run)]}), self.workspace, [], secret, True),
            ('--add-dir', box(), self.workspace, ['--add-dir', str(run)], secret, True),
            *((f'its own rule {rule}', box(permissions={'allow': [rule.format(run=run, work=self.work)]}), self.workspace, [], secret, asked) for rule, asked in (
                ('Edit(/{run}/**)', True), ('Write(/{work}/private-*)', True), ('MultiEdit(/x)', True), ('Edit', True), ('NotebookEdit(../private-run/**)', True),
                ('Edit(/../private-run/**)', True), ('Edit(./x)', False), ('Edit(/{work}/elsewhere/**)', False), ('Read(/{run}/**)', False), ('Bash(echo /{run})', False))), ('a relative --add-dir', box(), self.workspace, ['--add-dir', '../private-run'], secret, True),
        ]
        for label, plugin, workspace, args, native, asked in rows:
            with self.subTest(label), patch.object(native_settings, 'verdict', return_value=(None, None)):
                self.helper('helper', settings=plugin)
                context = self.context(workspace=str(workspace))
                context = replace(context, environment={**context.environment, 'MV2_RUN_DIR': str(run)})
                found = self.configure(args=args, native_settings=native).spawn(context).weakened_limits
                mine = [item for item in found if 'the file that holds these settings' in item.what]
                self.assertEqual(len(mine), asked, found)
                for item in mine:
                    self.assertIn(str(place), item.keep)
                    self.assertNotIn('TOKEN', f'{item.what}{item.by}{item.keep}')

    @run_in_process
    def test_what_weakens_a_plugins_limits_is_named_with_its_source(self):
        """A person requires a plugin for its limits; a flag or a settings file can open them while the plugin is still
        proved, and nothing else shows it. A warning for what doesn't weaken them would be asked at every start."""
        home, project = self.work / 'claude-home', self.workspace / '.claude'
        home.mkdir()
        project.mkdir()
        user, shared, local = home / 'settings.json', project / 'settings.json', project / 'settings.local.json'
        managed = self.work / 'managed.json'
        self.enterContext(patch.object(native_settings, 'managed_settings_files', return_value=[managed]))
        box = {'sandbox': {'enabled': True, 'filesystem': {'denyRead': ['/key']}}}
        strict = {'sandbox': {**box['sandbox'], 'allowUnsandboxedCommands': False}}
        writes, rule = {'sandbox': {'filesystem': {'allowWrite': ['/secret-place']}}}, {'permissions': {'allow': ['Edit(//secret-place/**)']}}
        folder = {'permissions': {'additionalDirectories': ['/secret-place']}}
        site = {'sandbox': {'network': {'allowedDomains': ['secret-place.example']}}}
        add, skip = ['--add-dir', '/secret-place'], ['--dangerously-skip-permissions']
        bypass, plan = ['--permission-mode', 'bypassPermissions'], {'permissions': {'defaultMode': 'plan'}}
        definition = str(self.definition)
        rows = [  # (what, the plugin's settings, the definition, files, (words of each warning))
            ('nothing', box, {}, {}, []),
            ('a folder flag', box, {'args': add}, {}, [('--add-dir', f'--add-dir in {definition}')]),
            ('a folder flag, strict', strict, {'args': add}, {}, [('--add-dir', definition)]),
            ('a folder flag, joined', box, {'args': ['--add-dir=/secret-place']}, {}, [('--add-dir', definition)]),
            ('two folders', box, {'args': [*add, '/else']}, {}, [('--add-dir', definition)] * 2),
            ("a folder the plugin has already", {**box, **folder}, {'args': [*add, '/secret-place/']}, {}, []),
            ("a folder inside it", {**box, **folder}, {'args': ['--add-dir', '/secret-place/in/it', '--add-dir=/secret-place/../secret-place/x']}, {}, []),
            ("a folder beside it", {**box, **folder}, {'args': ['--add-dir', '/secret-place-2', '--add-dir=/secret-place/../else']}, {}, [('--add-dir', definition)] * 2),
            ("the same words with ~", {**box, 'permissions': {'additionalDirectories': ['~/secret-place']}}, {'args': ['--add-dir=~/secret-place']}, {}, []),
            ("~, which may be another folder", {**box, 'permissions': {'additionalDirectories': [os.path.expanduser('~/secret-place')]}}, {'args': ['--add-dir=~/secret-place']}, {}, [('--add-dir', definition)]),
            ("a relative folder", {**box, 'permissions': {'additionalDirectories': [str(self.workspace), os.getcwd()]}}, {'args': ['--add-dir', 'secret-place']}, {}, [('--add-dir', definition)]),
            ("a folder mv2 gives already", box, {'args': ['--add-dir', '{agent_dir}']}, {}, []),
            ("a folder the definition has already: said once", box, {'args': add, 'native_settings': folder}, {}, [('an extra folder', 'settings.native_settings')]),
            ('no permission prompts', box, {'args': skip}, {}, [('--dangerously-skip-permissions, a command can leave', definition)]),
            ('no permission prompts, strict', strict, {'args': skip}, {}, []),
            ('bypass mode', box, {'args': bypass}, {}, [('--permission-mode, a command can leave', definition)]),
            ('auto mode', box, {'args': ['--permission-mode', 'auto']}, {}, [('--permission-mode, a command can leave', definition)]),
            ('auto mode, strict', strict, {'args': ['--permission-mode', 'auto']}, {}, []),
            ('accept edits', box, {'args': ['--permission-mode', 'acceptEdits']}, {}, []),
            ('refuse what would ask', box, {'args': ['--permission-mode', 'dontAsk']}, {}, []),
            ('plan mode beside a sandbox', box, {'args': ['--permission-mode', 'plan']}, {}, []),
            ("a mode in the definition", box, {'native_settings': {'permissions': {'defaultMode': 'bypassPermissions'}}}, {}, [('permissions.defaultMode', 'settings.native_settings')]),
            ("a mode in the definition, strict", strict, {'native_settings': {'permissions': {'defaultMode': 'bypassPermissions'}}}, {}, []),
            ('an allowed tool', box, {'args': ['--allowedTools', 'Edit(//secret-place/**)']}, {}, []),
            ("the person's own strict sandbox", box, {'args': skip, 'native_settings': {'sandbox': {'enabled': True, 'allowUnsandboxedCommands': False}}}, {}, []),
            ("the definition's folder", box, {'native_settings': folder}, {}, [('an extra folder', 'settings.native_settings')]),
            ("the definition's folder, strict", strict, {'native_settings': folder}, {}, [('an extra folder', 'settings.native_settings')]),
            ("the definition's rule", box, {'native_settings': rule}, {}, [('an allow rule', 'settings.native_settings')]),
            ('the same in the definition', box, {'native_settings': box}, {}, []),
            ("a stricter definition", box, {'native_settings': {'sandbox': {'filesystem': {'denyRead': ['/more']}, 'credentials': {'files': [{'path': '/a', 'mode': 'deny'}]}}, 'permissions': {'deny': ['Bash']}}}, {}, []),
            *((f'{name}: {label}', box, {}, {path: text}, [(words, str(path))])
              for name, path in (('user', user), ('project', shared), ('local', local), ('managed', managed))
              for label, text, words in (('writes', writes, 'sandbox.filesystem.allowWrite'), ('rule', rule, 'an allow rule'), ('folder', folder, 'an extra folder'))),
            ('local: a site', box, {}, {local: site}, [('sandbox.network.allowedDomains', str(local))]),
            ('local: a site rule', box, {}, {local: {'permissions': {'allow': ['WebFetch(domain:secret-place.example)']}}}, [('an allow rule', str(local))]),
            *((f'{name}: {key}', box, ({'native_settings': {'sandbox': value}} if path is None else {}), ({} if path is None else {path: {'sandbox': value}}),
               [(f'sandbox.{key}', 'settings.native_settings' if path is None else str(path))] if key != 'filesystem.allowRead' or path not in (shared, local) else [])
              for name, path in (('definition', None), ('user', user), ('managed', managed), ('project', shared), ('local', local))
              for key, value in (('excludedCommands', {'excludedCommands': ['git']}), ('network.allowUnixSockets', {'network': {'allowUnixSockets': ['/secret-place']}}),
                                 ('network.allowAllUnixSockets', {'network': {'allowAllUnixSockets': True}}), ('network.allowLocalBinding', {'network': {'allowLocalBinding': True}}),
                                 ('filesystem.allowRead', {'filesystem': {'allowRead': ['/secret-place']}}), ('enableWeakerNestedSandbox', {'enableWeakerNestedSandbox': True}),
                                 ('enableWeakerNetworkIsolation', {'enableWeakerNetworkIsolation': True}))),
            ('commands outside it, strict', strict, {'native_settings': {'sandbox': {'excludedCommands': ['git']}}}, {}, [('sandbox.excludedCommands', 'settings.native_settings')]),
            ('left off or empty', box, {'native_settings': {'sandbox': {'excludedCommands': [], 'network': {'allowAllUnixSockets': False, 'allowLocalBinding': False},
                                                                          'allowNewRepositories': False, 'allowNestedUserNamespaces': False,
                                                                          'filesystem': {'disabled': False}}}}, {}, []),
            *((f'turned on: {key}', box, {'native_settings': {'sandbox': value}}, {}, [(f'sandbox.{key}', 'settings.native_settings')]) for key, value in (
                ('allowNewRepositories', {'allowNewRepositories': True}), ('allowNestedUserNamespaces', {'allowNestedUserNamespaces': True}),
                ('filesystem.disabled', {'filesystem': {'disabled': True}}))),
            *((f'a loose false: {key}', box, {'native_settings': {'sandbox': value}}, {}, [(f'sandbox.{key}', 'settings.native_settings')]) for key, value in (
                ('failIfUnavailable', {'failIfUnavailable': False}), ('network.strictAllowlist', {'network': {'strictAllowlist': False}}), ('newKey', {'newKey': False}), ('other', {'other': []}))),
            ('managed: turned off', box, {}, {managed: {'sandbox': {'enabled': False}}}, None),
            ('commands outside it, a file, strict', strict, {}, {local: {'sandbox': {'excludedCommands': ['git']}}}, []),
            ('user: a path and a key nobody knows', box, {}, {user: {'permissions': {'allow': ['WebSearch', 'Update(//x)', 'Write(//x)']}, 'sandbox': {'newKey': True}}},
             [('sandbox.newKey', str(user)), ('an allow rule', str(user))]),
            *((f'{name}: {", ".join(rules)}', box, ({'native_settings': {'permissions': {'allow': rules}}} if path is None else {}), ({} if path is None else {path: {'permissions': {'allow': rules}}}),
               [(words, 'settings.native_settings' if path is None else str(path))])
              for name, path in (('definition', None), ('user', user), ('managed', managed), ('project', shared), ('local', local))
              for rules, words in ((['Bash'], 'allow rules for Bash commands'), (['Bash(git:*)', 'Bash(ls)', 'Monitor(secret-place)'], 'allow rules for Bash and Monitor commands'), (['PowerShell'], 'allow rules for PowerShell commands'))),
            *((f'{name}: a shell rule, strict', strict, ({'native_settings': {'permissions': {'allow': ['Bash(git:*)']}}} if path is None else {}), ({} if path is None else {path: {'permissions': {'allow': ['Bash(git:*)']}}}), [])
              for name, path in (('definition', None), ('user', user), ('managed', managed), ('project', shared), ('local', local))),
            *((f'a shell rule in a flag: {args}', box, {'args': args}, {}, [('With allow rules for Bash commands in --allowedTools', definition)])
              for args in (['--allowedTools', 'Edit', 'Bash(git:*)'], ['--allowed-tools=Edit,Bash(echo secret-place)'], ['--allowedTools', 'Read Bash'])),
            ('a shell rule in a flag, strict', strict, {'args': ['--allowedTools', 'Bash(git:*)']}, {}, []),
            ('a shell rule the plugin has', {**box, 'permissions': {'allow': ['Bash(git:*)']}}, {}, {local: {'permissions': {'allow': ['Bash(git:*)']}}}, []),
            ('strict, taken back by the administrator', strict, {'args': skip}, {managed: {'sandbox': {'allowUnsandboxedCommands': True}}}, None),
            ("the person's strict, taken back by the administrator", box, {'args': skip, 'native_settings': {'sandbox': {'allowUnsandboxedCommands': False}}}, {managed: {'sandbox': {'allowUnsandboxedCommands': True}}},
             [('--dangerously-skip-permissions', definition), ('sandbox.allowUnsandboxedCommands', str(managed))]),
            ("the administrator's strict", box, {'args': skip}, {managed: {'sandbox': {'allowUnsandboxedCommands': False}}}, []),
            *((f"the user's own file forbids leaving: {label}", box, {'args': args}, {user: {'sandbox': {'allowUnsandboxedCommands': False}, **text}}, [])
              for label, args, text in (('a flag', skip, {}), ('a tool flag', ['--allowedTools', 'Bash'], {}), ('a rule', [], {'permissions': {'allow': ['Bash']}}), ('a mode', [], {'permissions': {'defaultMode': 'auto'}}))),
            ("the user's own file forbids leaving, a project opens it", box, {}, {user: {'sandbox': {'allowUnsandboxedCommands': False}}, local: writes}, [('allowWrite', str(local))]),
            ("the user's own file forbids leaving, the definition doesn't", box, {'args': skip, 'native_settings': {'sandbox': {'allowUnsandboxedCommands': True}}}, {user: {'sandbox': {'allowUnsandboxedCommands': False}}}, [('--dangerously-skip-permissions', definition)]),
            *((f'user: {mode}', box, {}, {user: {'permissions': {'defaultMode': mode}}}, [('permissions.defaultMode', str(user))]) for mode in ('bypassPermissions', 'auto')),
            ('user: a mode, strict', strict, {}, {user: {'permissions': {'defaultMode': 'bypassPermissions'}}}, []),
            ('user: a mode the plugin set', {**box, 'permissions': {'defaultMode': 'acceptEdits'}}, {}, {user: {'permissions': {'defaultMode': 'auto'}}}, []),
            *((f'{path.name}: {label}, strict', strict, {}, {path: text}, []) for path in (shared, local)
              for label, text in (('writes', writes), ('rule', rule), ('folder', folder), ('a site', site))),
            ("user: writes, strict, which wasn't run", strict, {}, {user: writes}, [('allowWrite', str(user))]),
            *((f'local: {label}', box, {}, {local: text}, []) for label, text in (
                ('turned off', {'sandbox': {'enabled': False}}),
                ('reads', {'sandbox': {'filesystem': {'allowRead': ['/key']}}}), ('a mode', {'permissions': {'defaultMode': 'bypassPermissions'}}),
                ('rules that open nothing', {'permissions': {'allow': ['Edit', 'Write', 'MultiEdit', 'NotebookEdit', '*', 'mcp__x__y', 'WebSearch', 'Read(//x)', 'Update(//x)', 'Newest']}}), ('more denied', {'sandbox': {'filesystem': {'denyWrite': ['/x']}}}),
                ('not its shape', {'permissions': {'allow': [5], 'additionalDirectories': 'x'}}), ('a number', {'permissions': {'allow': 5}}), ('text', {'permissions': {'allow': 'Bash'}}),
                ('settings as text', {'sandbox': 'x', 'permissions': 'x'}), ('a folder as a number', {'permissions': {'additionalDirectories': 5}}))),
            ('a plugin without limits', {'hooks': {'PreCompact': []}}, {'args': [*add, *skip]}, {local: writes}, []),
            ('plan mode, skipped', plan, {'args': skip}, {}, [('--dangerously-skip-permissions overrides its permission mode', definition)]),
            ('plan mode, another', plan, {'args': bypass}, {}, [('--permission-mode overrides its permission mode', definition)]),
            ('plan mode, the same', plan, {'args': ['--permission-mode', 'plan']}, {}, []),
            ('accept edits, stricter', {'permissions': {'defaultMode': 'acceptEdits'}}, {'args': ['--permission-mode', 'default']}, {}, []),
            ('plan mode, a newer mode', plan, {'args': ['--permission-mode', 'newest']}, {}, [('--permission-mode overrides', definition)]),
            ('plan mode, accept edits', plan, {'args': ['--permission-mode', 'acceptEdits']}, {}, [('--permission-mode overrides', definition)]),
            ('plan mode, a file', plan, {}, {local: {'permissions': {'defaultMode': 'bypassPermissions'}}}, []),
            ('a deny rule', {'permissions': {'deny': ['Bash']}}, {'args': skip}, {}, []), ('an ask rule', {'permissions': {'ask': ['Bash']}}, {'args': skip}, {}, []),
        ]
        for label, settings, definition_settings, files, expected in rows:
            with self.subTest(label):
                for path in (user, shared, local, managed):
                    path.unlink(missing_ok=True)
                for path, text in files.items():
                    path.write_text(json.dumps(text))
                self.helper('helper', settings=settings)
                command = self.run_one(self.configure(**definition_settings))
                found = command.weakened_limits
                if expected is None:  # the plugin isn't all there, so core refuses it as required
                    self.assertEqual((command.proved_plugins, found), ((), ()))
                    continue
                self.assertEqual(len(found), len(expected), found)
                for warning, (what, by) in zip(found, expected):
                    self.assertEqual(warning.plugin, 'helper')
                    self.assertIn(what, warning.what)
                    self.assertIn(by, warning.by)
                    self.assertRegex(warning.keep, '^Remove ')
                    self.assertRegex(warning.fingerprint, '^[0-9a-f]{64}$')
                    self.assertNotIn('secret-place', ' '.join((warning.what, warning.by, warning.keep)))
        for path in (user, shared, local, managed):
            path.unlink(missing_ok=True)
        with self.subTest('an entry that is not text'):
            from multiverse.harnesses.claude import weaker
            self.assertEqual(weaker.opened({'permissions': {'allow': [5, 'Edit(//x)', 'Bash']}}, box, False), ['permissions.allow', 'permissions.shell'])
        with self.subTest('two modes: which one Claude takes is not left open'):
            for first, second in (('plan', 'bypassPermissions'), ('bypassPermissions', 'plan')):
                with self.assertRaisesRegex(LaunchRefused, '--permission-mode is given twice with different values'):
                    self.run_one(self.configure(args=['--permission-mode', first], spawn_args=[f'--permission-mode={second}']))
            self.helper('helper', settings=plan)
            self.assertEqual(self.run_one(self.configure(args=['--permission-mode', 'plan', '--permission-mode', 'plan'])).weakened_limits, ())
        with self.subTest('only a plugin that is proved'):
            self.helper('helper', settings=box)
            self.helper('other', settings=box)
            with patch.object(claude_proof, 'explain', return_value=(('other',), {'helper': 'why'})):
                self.assertEqual([item.plugin for item in self.run_one(self.configure(args=add)).weakened_limits], ['other'])
            self.enable('other', False)
        self.helper('helper', settings=box)
        def one(text, path=local):
            path.write_text(json.dumps(text))
            [warning] = self.run_one(self.configure()).weakened_limits
            path.unlink()
            return warning
        with self.subTest('a changed value needs a new answer'):
            again = {'sandbox': {'filesystem': {'allowWrite': ['/another']}}}
            self.assertEqual(one(writes).fingerprint, one(writes).fingerprint)
            self.assertEqual(len({one(writes).fingerprint, one(again).fingerprint, one(writes, shared).fingerprint}), 3)
        with self.subTest('how to keep it'):
            self.assertIn('Claude saves "always allow" answers there', one(rule).keep)
            self.assertNotIn('always allow', one(rule, shared).keep)
            for path, hint in ((local, True), (shared, True), (user, False), (managed, False)):
                self.assertEqual('allowUnsandboxedCommands to false' in one(writes, path).keep, hint, path)
        with self.subTest('a tip that an administrator overrides is left out'):
            for args, content in ((skip, {}), (bypass, {}), (['--allowedTools', 'Bash'], {}), ([], writes), ([], rule),
                                  ([], {'permissions': {'allow': ['Bash']}})):
                for value, hint in ((None, True), (True, False), ('yes', False)):
                    managed.write_text(json.dumps({} if value is None else {'sandbox': {'allowUnsandboxedCommands': value}}))
                    local.write_text(json.dumps(content))
                    found = [item.keep for item in self.run_one(self.configure(args=args)).weakened_limits if item.by != str(managed)]
                    self.assertTrue(found and all('Remove ' in keep for keep in found), (args, content, value))
                    self.assertEqual({'allowUnsandboxedCommands to false' in keep for keep in found}, {hint}, (args, content, value))
            local.unlink()
            managed.unlink()
        with self.subTest('two managed files: the last wins'):
            later = self.work / 'managed-later.json'
            for first, last, count in ((True, False, 0), (False, True, 1)):
                for path, value in ((managed, first), (later, last)):
                    path.write_text(json.dumps({'sandbox': {'allowUnsandboxedCommands': value}}))
                with patch.object(native_settings, 'managed_settings_files', return_value=[managed, later]):
                    found = self.run_one(self.configure(args=skip)).weakened_limits
                self.assertEqual(sum('--dangerously-skip-permissions' in item.by for item in found), count, (first, last))
            managed.unlink()
            later.unlink()
        with self.subTest('resume and wake too; never in a plain launch'):
            local.write_text(json.dumps(writes))
            for mode, operation in (('resume', None), ('resume', 'wake')):
                self.assertEqual(len(self.run_one(self.configure(), mode, operation).weakened_limits), 1)
            self.assertEqual(self.run_one(self.configure(inbox_bridge=False)).weakened_limits, ())
            local.unlink()
        with self.subTest("on Linux, a required plugin's sandbox without failIfUnavailable is noted"):
            # Claude runs commands without a sandbox it can't start there, and no check of mv2's sees that.
            from multiverse.harnesses.claude import plugin_checks
            sure = {'sandbox': {'failIfUnavailable': True}}
            for platform, required, plugin, config, noted in (
                    ('linux', True, box, {}, True), ('linux', True, {'sandbox': {**box['sandbox'], **sure['sandbox']}}, {}, False),
                    ('linux', True, box, {'native_settings': sure}, False), ('linux', True, {'hooks': {}}, {}, False),
                    ('linux', False, box, {}, False), ('darwin', True, box, {}, False)):
                self.helper('helper', settings=plugin)
                with self.subTest(platform=platform, required=required, plugin=plugin, config=config), \
                        patch.object(plugin_checks.sys, 'platform', platform), \
                        patch.object(claude_module.requirements, 'required_by', return_value={'helper': [str(self.root)]} if required else {}):
                    problems = self.run_one(self.configure(**config)).plugins.get('problems', [])
                    self.assertEqual(any('without failIfUnavailable' in problem for problem in problems), noted, problems)

    def test_claudes_check_touches_nothing_of_the_persons_and_is_remembered(self):
        """The check starts the real Claude, so it must run no hook, read no setting and write no file of the person's,
        and a warm launch must not pay for it; a break shows only as a slow launch or an odd entry in ~/.claude."""
        native = {'permissions': {'deny': ['Bash']}, 'outputStyle': 'Explanatory'}
        with self.subTest('not without explicit settings'):
            self.run_one(self.configure())
            self.assertEqual(self.asked(), [])
        with self.subTest('isolated, on a copy'):
            adapter = self.configure(native_settings=native)
            with patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'secret', 'CLAUDE_CONFIG_DIR': '/persons', 'MV2_AGENT_ID': 'x'}):
                command = self.run_one(adapter)
            [call] = self.asked()
            for words in (['--setting-sources', ''], ['--safe-mode'], ['--no-session-persistence'], ['--strict-mcp-config']):
                at = call['words'].index(words[0])
                self.assertEqual(call['words'][at:at + len(words)], words)
            home = call['env']['HOME']
            self.assertNotEqual(home, os.environ['HOME'])
            self.assertTrue(call['env']['CLAUDE_CONFIG_DIR'].startswith(home))
            self.assertTrue(os.path.realpath(call['cwd']).startswith(os.path.realpath(home)))
            self.assertFalse(Path(home).exists())
            self.assertLessEqual({key for key in call['env'] if not key.startswith('__')},
                                 {'PATH', 'TMPDIR', 'LANG', 'LC_ALL', 'LC_CTYPE', 'USER', 'LOGNAME', 'HOME', 'PWD', 'SHLVL', '_',
                                  'CLAUDE_CONFIG_DIR', 'DISABLE_AUTOUPDATER', 'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'})
            # The marker stands in for the person's style in the copy only; mv2's own values are stand-ins there.
            self.assertEqual(call['settings']['outputStyle'], 'Learning')
            self.assertNotIn('real-', json.dumps(call['settings']))
            self.assertNotIn(str(self.agent), json.dumps(call['settings']))
            self.assertEqual(self.settings_of(command)['outputStyle'], 'Explanatory')
            self.assertNotIn('--setting-sources', command.argv)
        with self.subTest('a sign-in command is not in the copy, since Claude would run it, and changing it checks again'):
            sign_in = {**dict.fromkeys(native_settings.SIGN_IN, 'touch /nowhere'), 'env': {'CLAUDE_CODE_USE_BEDROCK': '1'}}
            for extra in ({}, {'apiKeyHelper': 'another'}):
                before = len(self.asked())
                command = self.run_one(self.configure(native_settings={**native, **sign_in, **extra}))
                [call] = self.asked()[before:]
                self.assertEqual(set(call['settings']), {'permissions', 'outputStyle', 'crossSessionInbound'})
                self.assertEqual(self.settings_of(command)['awsAuthRefresh'], 'touch /nowhere')
            for key in native_settings.SIGN_IN:
                with self.assertRaisesRegex(LaunchRefused, key):
                    self.run_one(self.configure(native_settings={key: 5}))
            for path in native_settings.proofs().iterdir():
                path.unlink()
            self.run_one(self.configure(native_settings=native))
            self.calls.unlink()
            for path in native_settings.proofs().iterdir():
                path.unlink()
            self.run_one(self.configure(native_settings=native))
        with self.subTest('on Linux a sandbox is checked every time'):
            boxed = self.configure(native_settings={'sandbox': {'enabled': True}})
            with patch.object(native_settings.sys, 'platform', 'linux'):
                for seeded in (False, False, True):
                    if seeded:  # an earlier mv2 kept a proof on Linux too
                        kept = len(list(native_settings.proofs().iterdir()))
                        with patch.object(native_settings, '_sandbox_on', return_value=False):
                            self.run_one(boxed)
                        self.assertEqual(len(list(native_settings.proofs().iterdir())), kept + 1)
                    before = len(self.asked())
                    self.run_one(boxed)
                    self.assertEqual(len(self.asked()), before + 1, seeded)
            self.calls.unlink()
            for path in native_settings.proofs().iterdir():
                path.unlink()
            self.run_one(self.configure(native_settings=native))
        with self.subTest('the proof is for every agent, and holds no values'):
            self.agent = self.agent.with_name(str(uuid4()))
            self.run_one(self.configure(native_settings=native), 'resume')
            self.assertEqual(len(self.asked()), 1)
            [proof] = native_settings.proofs().iterdir()
            self.assertEqual(proof.read_bytes(), b'')
            self.assertEqual(stat.S_IMODE(proof.stat().st_mode), 0o600)
        with self.subTest('a changed value, Claude, mode or managed file is checked again'):
            for label, change in (('value', lambda: self.configure(native_settings={**native, 'x': 1})),
                                  ('mode', lambda: self.configure(native_settings=native, inbox_bridge=False)),
                                  ('claude', lambda: (self.stand_in(version='2.1.335'), self.configure(native_settings=native))[1])):
                before = len(self.asked())
                self.run_one(change())
                self.assertEqual(len(self.asked()), before + 1, label)
            with patch('multiverse.harnesses.claude.claude_version', return_value=(2, 1, 999)):  # a wrapper stays the same file
                before = len(self.asked())
                self.run_one(self.configure(native_settings=native))
                self.assertEqual(len(self.asked()), before + 1, 'version')
            managed = self.work / 'managed.json'
            managed.write_text('{}')
            with patch.object(native_settings, 'managed_settings_files', return_value=[managed]):
                before = len(self.asked())
                self.run_one(self.configure(native_settings=native))
                self.assertEqual(len(self.asked()), before + 1)
            (self.workspace / 'own.json').write_text('{"y": 1}')
            adapter = self.configure(args=['--settings', 'own.json'])
            self.run_one(adapter)
            (self.workspace / 'own.json').write_text('{"y": 2}')
            before = len(self.asked())
            self.run_one(adapter)
            self.assertEqual(len(self.asked()), before + 1, 'file')
        with self.subTest('a failure, a link and an unwritable folder are not proofs'):
            bad = self.configure(native_settings={'quiet drop': 1})
            for _ in range(2):
                before = len(self.asked())
                with self.assertRaises(LaunchRefused):
                    self.run_one(bad)
                self.assertEqual(len(self.asked()), before + 1)
            folder, empty = native_settings.proofs(), self.work / 'empty'
            empty.touch()
            for proof in folder.iterdir():
                proof.unlink()
                proof.symlink_to(empty)
            before = len(self.asked())
            self.run_one(self.configure(native_settings=native))
            self.assertEqual(len(self.asked()), before + 1)
            with patch.object(native_settings, 'KEPT_PROOFS', 2):
                for number in range(4):
                    self.run_one(self.configure(native_settings={'n': number}))
            self.assertEqual(len([path for path in folder.iterdir() if not path.is_symlink()]), 2)
        with self.subTest('pruning takes only its own empty files, and nothing is reached through a link'):
            others = [folder / 'notes.txt', folder / ('a' * 64), folder / ('b' * 63)]
            (folder / 'empty.txt').touch()
            os.utime(folder / 'empty.txt', (1, 1))
            for path in others:
                path.write_text('mine')
                os.utime(path, (1, 1))
            with patch.object(native_settings, 'KEPT_PROOFS', 1):
                self.run_one(self.configure(native_settings={'n': 'last'}))
            self.assertEqual([path.read_text() for path in others], ['mine'] * 3)
            self.assertTrue((folder / 'empty.txt').exists())
            elsewhere = self.work / 'elsewhere'
            for link in (folder, folder.parent):
                link.rename(link.with_name(link.name + '-real'))
                elsewhere.mkdir(exist_ok=True)
                (elsewhere / 'claude-settings').mkdir(exist_ok=True)
                link.symlink_to(elsewhere)
                for _ in range(2):
                    before = len(self.asked())
                    self.run_one(self.configure(native_settings={'linked': link.name}))
                    self.assertEqual(len(self.asked()), before + 1, link)
                self.assertEqual([path for path in elsewhere.rglob('*') if path.is_file()], [])
                link.unlink()
                link.with_name(link.name + '-real').rename(link)

    @run_in_process
    def test_a_check_that_cannot_finish_keeps_a_plugin_and_refuses_where_limits_could_be_lost(self):
        """A busy machine, or a script that needs the person's home, can stop the check though Claude runs. Refusing
        there would stop every agent, and going on beside a sandbox could lose it, which looks like a normal start."""
        def hook(event):
            return {'hooks': {event: [{'hooks': [{'type': 'command', 'command': 'guard'}]}]}}

        def timeout():
            raise native_settings.TimedOut

        def hang(path, settings, seconds):
            timeout()

        home, broken, silent = 'it exited with 126 in an empty home folder', {'broken': True}, 'it gave no usable answer'
        crash, no = f'{native_settings.UNKNOWN} (it exited with 1 {native_settings.EMPTY_HOME})', 'Claude would drop all of these settings'
        cases = {'crashes': (broken, None, home), 'crashes, no version': ({**broken, 'version': 'unknown'}, None, home),
                 'hangs': ({}, hang, 'it ran out of time'), 'answers without a style': ({'silent': True}, None, silent),
                 'does not know an option': ({'unknown': True, 'version': '2.2.0'}, None, 'it does not know an option that the check uses')}
        advice = {home: 'set settings.executable to Claude itself', 'it ran out of time': 'Try again'}
        advice.update(dict.fromkeys((silent, 'it does not know an option that the check uses'), 'check that settings.executable is Claude Code'))
        harmless = {'compaction': hook('PreCompact'), 'a start': hook('SessionStart'), 'an interrupt': hook('Interrupt'), 'an allow rule': {'permissions': {'allow': ['Read']}},
                    'a folder': {'permissions': {'additionalDirectories': ['/x']}}, 'its look': {'statusLine': {'type': 'command', 'command': 'x'}}}
        limiting = {'a sandbox': ({'sandbox': {'enabled': True}}, 'sandbox'), 'a deny rule': ({'permissions': {'deny': ['Bash']}}, 'permissions.deny'),
                    'an ask rule': ({'permissions': {'ask': ['Bash']}}, 'permissions.ask'),
                    'a mode': ({'permissions': {'defaultMode': 'plan'}}, 'permissions.defaultMode'),
                    'a switch': ({'permissions': {'disableBypassPermissionsMode': 'disable'}}, 'permissions.disableBypassPermissionsMode'),
                    'a tool hook': (hook('PreToolUse'), 'hooks.PreToolUse'), 'a permission hook': (hook('PermissionRequest'), 'hooks.PermissionRequest'),
                    'a hook nobody knows': (hook('Newest'), 'hooks.Newest'), 'a key nobody knows': ({'newKey': True}, 'newKey')}
        for label, (options, ask, why) in cases.items():
            self.stand_in(**options)
            patched = patch.object(native_settings, '_ask', side_effect=ask) if ask else contextlib.nullcontext()
            with patched:
                for name, settings in harmless.items():
                    for mode, operation in (('spawn', None), ('resume', None), ('resume', 'wake'))[:3 if name == 'compaction' else 1]:
                        with self.subTest('kept', check=label, plugin=name, mode=mode, operation=operation):
                            self.helper('helper', settings=settings, environment={'HELPER': '1'})
                            command = self.run_one(self.configure(), mode, operation)
                            record = command.plugins['plugins']['helper']
                            self.assertEqual((record['state'], command.environment['HELPER']), ('loaded', '1'))
                            self.assertNotIn('problem', record)  # the launch's, not the plugin's
                            self.assertEqual(command.plugins['problems'], [f'the Claude settings of plugin helper were not checked: {why}'])
                            self.assertFalse(native_settings.proofs().exists() and list(native_settings.proofs().iterdir()))
                for name, (settings, key) in limiting.items():
                    for mode, operation in (('spawn', None), ('resume', 'wake'))[:2 if name == 'a sandbox' else 1]:
                        with self.subTest('refused', check=label, plugin=name, operation=operation):
                            self.helper('helper', settings=settings)
                            with self.assertRaises(LaunchRefused) as refused:
                                self.run_one(self.configure(), mode, operation)
                            for word in (f'plugin helper sets {key},', why, advice.get(why, why)):
                                self.assertIn(word, str(refused.exception))
                            self.assertNotIn('newer', str(refused.exception))
                self.helper('helper', settings=hook('PreCompact'))
                with self.subTest("refused: another plugin's limits", check=label):
                    self.helper('limits', settings={'sandbox': {'enabled': True}})
                    with self.assertRaisesRegex(LaunchRefused, 'plugins helper, limits .* plugin limits sets sandbox'):
                        self.run_one(self.configure())
                    self.enable('limits', False)
                for native in (hook('PreCompact'), {'sandbox': {'enabled': True}}):
                    with self.subTest("refused: the person's own settings", check=label, native=native):
                        for off in ({}, {'MV2_PLUGINS': 'off'}):
                            with self.assertRaises(LaunchRefused) as refused, patch.dict(os.environ, off):
                                self.run_one(self.configure(native_settings=native))
                            for word in (why, advice.get(why, why)):
                                self.assertIn(word, str(refused.exception))
                        adapter = self.configure(native_settings=native)
                        with self.assertRaises(LaunchRefused) as refused:
                            adapter.validate_launch(self.context().check)
                        self.assertIn(advice.get(why, why), str(refused.exception))
                with self.subTest("kept: the person's own settings without limits", check=label):
                    adapter = self.configure(native_settings={'outputStyle': 'Explanatory'})
                    adapter.validate_launch(self.context().check)
                    notes = [f'the Claude settings of {self.definition}: settings.native_settings were not checked: {why}',
                             f'the Claude settings of plugin helper were not checked: {why}']
                    self.assertEqual(self.run_one(adapter).plugins['problems'], notes)
                    with patch.dict(os.environ, {'MV2_PLUGINS': 'off'}):
                        self.assertEqual(self.run_one(adapter).plugins['problems'], [*notes[:1], 'MV2_PLUGINS=off: no plugin is in this launch'])
                    with patch('multiverse.plugins.loader.active', side_effect=OSError('broken')):
                        self.assertEqual(self.run_one(adapter).plugins['problems'], [*notes[:1], 'plugins were left out of this launch: OSError: broken'])
                with self.subTest('one note for plugins with one reason', check=label):
                    self.helper('other', settings=hook('Stop'))
                    self.assertEqual(self.run_one(self.configure()).plugins['problems'],
                                     [f'the Claude settings of plugins helper, other were not checked: {why}'])
                    self.enable('other', False)
        with self.subTest('too old to check: such a Claude takes no plugin settings, so only the person has some'):
            self.stand_in(version='2.1.100')
            self.enable('helper', False)
            self.assertIn('it is too old', self.run_one(self.configure(native_settings={'outputStyle': 'Explanatory'})).plugins['problems'][0])
            with self.assertRaisesRegex(LaunchRefused, 'it is too old: update it to 2.1.169 or newer.* sets sandbox'):
                self.run_one(self.configure(native_settings={'sandbox': {'enabled': True}}))
            self.stand_in()
            self.helper('helper', settings=hook('PreCompact'))
        with self.subTest('missing'):
            adapter = self.configure()
            self.claude.unlink()
            [note] = self.run_one(adapter).plugins['problems']
            self.assertEqual(note, f'the Claude settings of plugin helper were not checked: {self.claude} was not found')
            self.helper('helper', settings={'sandbox': {'enabled': True}})
            with self.assertRaisesRegex(LaunchRefused, f'{self.claude} was not found.* plugin helper sets sandbox'):
                self.run_one(adapter)
            self.helper('helper', settings=hook('PreCompact'))
        self.stand_in()
        with self.subTest('a crash with one plugin, twice, and none without it: refused, naming only that plugin'):
            for native in ({}, {'sandbox': {'enabled': True}}):
                self.helper('helper', settings={'statusLine': {'crash': True}})
                self.helper('other', settings=hook('PreCompact'))
                for mode, operation in (('spawn', None), ('resume', 'wake')):
                    self.refused(self.configure(**({'native_settings': native} if native else {})), ['helper'], 'Claude fails with its settings '
                                 '(it exited with 126 in an empty home folder) and works without them', mode=mode, operation=operation)
                self.enable('other', False)
        with self.subTest('one crash is tried again'):
            self.helper('helper', settings={'statusLine': {'crash once': str(self.work / 'crashed')}})
            command = self.run_one(self.configure())
            tries = [call for call in self.asked() if 'crash once' in call['settings'].get('statusLine', {})]
            self.assertEqual((command.plugins['plugins']['helper']['state'], len(tries)), ('loaded', 2))
            self.assertNotIn('problems', command.plugins)
        with self.subTest('a crash only together, twice, and none without them: refused, naming both'):
            together, alone = hook('PreCompact'), {'statusLine': {'crash beside hooks': True}}
            for first, second in ((together, alone), (alone, together)):
                self.helper('helper', settings=first)
                self.helper('other', settings=second)
                for native in ({}, {'native_settings': {'sandbox': {'enabled': True}}}):
                    self.refused(self.configure(**native), ['helper', 'other'], 'helper and other', 'together')
            with self.subTest('beside one that crashes alone'):
                self.helper('bad', settings={'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'crash'}]}]}})
                self.helper('helper', settings={'statusLine': {'type': 'command', 'command': 'x'}})
                self.enable('other', False)
                self.refused(self.configure(), ['bad'])
                self.enable('bad', False)
        pair = [Offer('a', claude_settings=hook('PreCompact')), Offer('b', claude_settings={'statusLine': {'x': 1}})]
        with self.subTest('several that crash together once are tried again'):
            answers = iter((crash, None))
            checks = self.checks(lambda settings, again=False: next(answers))
            self.assertIsNone(checks.validate(pair))
            self.assertEqual(checks.problems, [])
        with self.subTest('several that crash together, where Claude does not work without them either'):
            checks = self.checks(lambda settings, again=False: crash)
            self.assertIsNone(checks.validate(pair))
            self.assertEqual(checks.problems, [f'the Claude settings of plugins a, b were not checked: it exited with 1 {native_settings.EMPTY_HOME}'])
        with self.subTest('time that runs out never names a plugin that did not fail'):
            for limit in range(1, 9):  # together twice, without them, a twice, without it, b
                calls = []
                def prove(settings, again=False):
                    calls.append(1)
                    if len(calls) > limit:
                        timeout()
                    return crash if 'hooks' in settings else None
                plan = LaunchPlan()
                plan.plugins.update({offer.name: {'state': 'loaded'} for offer in pair})
                checks = self.checks(prove)
                kept = [offer.name for offer in plugin_harness._validated(pair, plan, checks)]
                self.assertEqual((sorted(plan.broken), [group for group, _ in plan.clashes]),
                                 ([], []) if limit < 3 else ([], [('a', 'b')]) if limit < 6 else (['a'], []), limit)
                self.assertNotIn('b', plan.broken)
                self.assertEqual(bool(checks.problems), limit < 7, limit)
        with self.subTest('one crash and no time left is no proof, also when Claude is known to work without the plugin'):
            real_run = native_settings.Budget.run
            def spend(budget, work):
                try:
                    return real_run(budget, work)
                finally:
                    budget.left = 0
            for settings in ({}, {'sandbox': {'enabled': True}}):
                adapter = self.configure(**({'native_settings': settings} if settings else {}))
                for known in (False, True):
                    self.helper('helper', settings={'statusLine': {'crash': True}})
                    if known:  # this remembers that Claude takes the rest
                        self.refused(adapter, ['helper'])
                    self.helper('helper', settings={'statusLine': {'crash once': str(self.work / f'spent-{known}-{bool(settings)}')}})
                    with patch.object(native_settings.Budget, 'run', spend):
                        if settings:
                            with self.assertRaisesRegex(LaunchRefused, 'it ran out of time.* sets sandbox'):
                                self.run_one(adapter)
                        else:
                            command = self.run_one(adapter)
                            self.assertEqual(command.plugins['plugins']['helper']['state'], 'loaded')
                            self.assertEqual(command.plugins['problems'], ['the Claude settings of plugin helper were not checked: it ran out of time'])
        with self.subTest('no time to try again: not finished'):
            self.helper('helper', settings={'statusLine': {'crash': True, 'late': 1}})
            real, tries = native_settings._ask, []
            def once(path, settings, seconds):  # only the second try with the plugin hangs
                tries.extend(['helper'] * ('statusLine' in settings))
                return hang(path, settings, seconds) if len(tries) == 2 and 'statusLine' in settings else real(path, settings, seconds)
            with patch.object(native_settings, '_ask', side_effect=once):
                self.assertEqual(self.run_one(self.configure()).plugins['problems'], ['the Claude settings of plugin helper were not checked: it ran out of time'])
        with self.subTest('its own limits are never dropped for a crash'):
            self.helper('helper', settings={'sandbox': {'enabled': 'yes'}})
            self.refused(self.configure(), ['helper'])
        with self.subTest("a person's settings are never compared with themselves"):
            answers = iter((crash, crash, None))
            checks = self.checks(lambda settings, again=False: next(answers))
            checks.person = True
            self.assertIsNone(checks.validate(()))
            self.assertEqual(list(checks.unchecked), [None])
        with self.subTest('works without it only if Claude says so'):
            checks = self.checks(lambda settings, again=False: crash if 'hooks' in settings else 'Claude does not take x')
            self.assertIsNone(checks.validate([Offer('a', claude_settings=hook('PreCompact'))]))
            self.assertEqual(list(checks.unchecked), ['a'])
        with self.subTest('Claude answers, so only that plugin is named'):
            for native in ({}, {'sandbox': {'enabled': True}}):
                self.helper('helper', settings={'statusLine': {'refused': True}})
                self.helper('other', settings=hook('PreCompact'))
                self.refused(self.configure(**({'native_settings': native} if native else {})), ['helper'])
                self.enable('other', False)
        offers = [Offer('a-limits', claude_settings={'sandbox': {'enabled': True}}), Offer('b-plain', claude_settings=hook('PreCompact'))]
        for label, together, limits, plain in (('the other runs out of time', no, None, timeout),
                                               ('only together a crash', crash, None, None), ('the limits crash', crash, crash, None)):
            # The first can't be told, so the limits refuse it; the others are about a plugin, or about both.
            broken = {'the other runs out of time': None, 'only together a crash': ['a-limits', 'b-plain'], 'the limits crash': ['a-limits']}[label]
            def prove(settings, again=False):
                found = {(True, True): together, (True, False): limits, (False, True): plain}.get(('sandbox' in settings, 'hooks' in settings))
                return found() if callable(found) else found
            with self.subTest("another plugin's limits are never dropped: " + label):
                plan = LaunchPlan()
                plan.plugins.update({offer.name: {'state': 'loaded'} for offer in offers})
                if broken is None:
                    with self.assertRaisesRegex(plugin_harness.Unproved, 'plugin a-limits sets sandbox'):
                        plugin_harness._validated(offers, plan, self.checks(prove))
                else:
                    plugin_harness._validated(offers, plan, self.checks(prove))
                    self.assertEqual(sorted({*plan.broken, *(name for group, _ in plan.clashes for name in group)}), broken)
        with self.subTest("a crash that only the person's settings cause"):
            self.helper('helper', settings=hook('PreCompact'))
            self.assertEqual(len(self.run_one(self.configure(native_settings={'statusLine': {'crash': True}})).plugins['problems']), 2)
            with self.assertRaisesRegex(LaunchRefused, 'native_settings sets sandbox'):
                self.run_one(self.configure(native_settings={'sandbox': {'enabled': 'yes'}}))
        with self.subTest('only a crash points to a plugin, not another unusable answer'):
            unusable = f'{native_settings.UNKNOWN} ({silent})'
            checks = self.checks(lambda settings, again=False: unusable if settings else None)
            self.assertIsNone(checks.validate([Offer('a', claude_settings=hook('PreCompact'))]))
            self.assertEqual(checks.unchecked, {'a': silent})
            self.assertFalse(native_settings.crashed(f'Claude does not take x {native_settings.EMPTY_HOME}'))
        with self.subTest('advice only for a check that did not finish'):
            self.assertEqual([native_settings.advice(text) for text in ('Claude does not take hooks.Stop.0.timeout', native_settings.LATE)],
                             ['', '. Try again'])
        with self.subTest('its own limits make Claude fail: refused, never dropped'):
            for beside in (False, True):
                self.helper('helper', settings={'sandbox': {'enabled': 'yes'}})
                if beside:
                    self.helper('other', settings=hook('PreCompact'))
                self.refused(self.configure(), ['helper'])
            self.enable('other', False)
        with self.subTest("a person's rule in Claude's own files is not at risk"):
            files = self.work / 'claude-home'
            files.mkdir()
            (files / 'settings.json').write_text(json.dumps({'permissions': {'deny': ['Bash']}, 'hooks': hook('PreToolUse')['hooks']}))
            self.stand_in(broken=True)
            self.helper('helper', settings=hook('PreCompact'))
            self.assertEqual(self.run_one(self.configure()).plugins['plugins']['helper']['state'], 'loaded')
            (files / 'settings.json').unlink()
        with self.subTest('a check that finishes later counts'):
            answers = iter((timeout, timeout, lambda: None))
            checks = self.checks(lambda settings, again=False: next(answers)())
            checks.candidate = checks.definition = {'outputStyle': 'x'}
            checks.person, offer, late = True, Offer('a', claude_settings=hook('PreCompact')), native_settings.LATE
            for offers, left in (([], {None: late}), ([offer], {None: late, 'a': late}), ([offer], {})):
                self.assertIsNone(checks.validate(offers))
                self.assertEqual((checks.unchecked, len(checks.problems)), (left, len(left)))
        with self.subTest('only a finished pass is remembered, and then nothing is said'):
            self.stand_in()
            self.enable('bad', False)
            loader.reset()
            self.assertNotIn('problems', self.run_one(self.configure()).plugins)

    def test_the_claude_that_is_checked_is_the_one_the_pane_starts(self):
        """The pane looks in mv2's own folder first, and runs in the workspace; a break checks another Claude, and the
        one that starts may take the sandbox differently."""
        def fake(path, name):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(CLAUDE.format(python=sys.executable, version='2.1.334', calls=str(self.work / f'asked-{name}'), sleep=0, broken=False, silent=False, unknown=False))
            path.chmod(0o755)
        fake(self.work / 'cli/claude', 'pane')
        fake(self.work / 'other/claude', 'mv2')
        fake(self.workspace / 'sub/claude', 'workspace')
        path = os.pathsep.join((str(self.work / 'cli'), str(self.work / 'other'), os.environ['PATH']))
        for executable, asked, path in (('claude', 'pane', path), ('sub/claude', 'workspace', path), ('claude', 'workspace', 'sub' + os.pathsep + path)):
            adapter = self.configure(native_settings={'sandbox': {'enabled': True}, 'statusLine': {'for': executable}}, executable=executable)
            for launch in ('preparing', 'validating'):
                for name in ('pane', 'mv2', 'workspace'):
                    (self.work / f'asked-{name}').unlink(missing_ok=True)
                for proof in native_settings.proofs().iterdir() if native_settings.proofs().exists() else ():
                    proof.unlink()
                with self.subTest(executable, launch=launch), patch.dict(os.environ, {'PATH': f"{self.work / 'other'}{os.pathsep}{os.environ['PATH']}"}):
                    context = self.context()
                    context.environment['PATH'] = path
                    adapter.spawn(context) if launch == 'preparing' else adapter.validate_launch(replace(context.check, environment=context.environment))
                    self.assertEqual([name for name in ('pane', 'mv2', 'workspace') if (self.work / f'asked-{name}').exists()], [asked])

    def test_what_claude_refuses_stops_the_launch_and_is_named(self):
        """A person expects a plugin they turned on to be used: an agent that starts without it, compaction's guard say,
        looks like any other. The wrong name would send them to fix a good plugin."""
        hook = {'hooks': {'PreCompact': [{'hooks': [{'type': 'command', 'command': 'guard'}]}]}}
        box, no = {'sandbox': {'enabled': True}}, {'quiet drop': True}
        looks = {'statusLine': {'refused': True}}
        rows = {  # plugins' settings -> the plugins that are named
            'its own limits': ({'one': {**box, **no}}, ['one']), 'a key nobody knows': ({'one': no}, ['one']),
            'its own limits, beside a good one': ({'one': {**box, **no}, 'two': hook}, ['one']),
            'together, one with limits': ({'one': {**box, 'both a': 1}, 'two': {'statusLine': {'both b': 1}}}, ['one', 'two']),
            'no limits': ({'one': looks}, ['one']), 'no limits, beside a good one': ({'one': looks, 'two': hook}, ['one']),
            'no limits, beside limits that are fine': ({'one': looks, 'two': box}, ['one']),
            'together, no limits': ({'one': {'statusLine': {'no hooks': 1}}, 'two': hook}, ['one', 'two']),
            'one alone, the rest together': ({'one': looks, 'three': {**box, 'both a': 1}, 'two': {'statusLine': {'both b': 1}}}, ['one', 'three', 'two']),
        }
        for label, (offers, expected) in rows.items():
            for mode, operation in (('spawn', None), ('resume', None), ('resume', 'wake')):
                with self.subTest(label, operation=operation, mode=mode):
                    for name in ('one', 'two', 'three'):
                        if name in offers:
                            self.helper(name, settings=offers[name])
                        else:
                            self.enable(name, False)
                    self.refused(self.configure(), expected, mode=mode, operation=operation)
        for name in ('one', 'two', 'three'):
            self.enable(name, False)
        for label, settings, refused in (('a sandbox', box, True), ('a deny rule', {'permissions': {'deny': ['Bash']}}, True),
                                         ('a tool hook', {'hooks': {'PreToolUse': hook['hooks']['PreCompact']}}, True),
                                         ('a key nobody knows', {'newKey': 1}, True), ('compaction', hook, False),
                                         ('an allow rule', {'permissions': {'allow': ['Read']}}, False)):
            with self.subTest('planning fails later: ' + label), patch.object(plugin_harness, '_agreeing', side_effect=OSError('broken')):
                self.helper('one', settings=settings)
                if refused:
                    with self.assertRaisesRegex(LaunchRefused, 'limits that one sets'):
                        self.run_one(self.configure())
                else:
                    self.assertIn('plugins were left out', self.run_one(self.configure()).plugins['error'])
        self.enable('one', False)
        for settings in ({**box, **no}, looks):
            with self.subTest("the person's own settings", settings=settings), self.assertRaisesRegex(LaunchRefused, 'would drop all of these settings'):
                self.run_one(self.configure(native_settings=settings))

    @staticmethod
    def checks(prove):
        from multiverse.harnesses.claude.plugin_checks import LaunchChecks
        return LaunchChecks(reserved=(), policy=dict, definition={}, where='', candidate={}, prove=prove, environment={}, model=None)

    def test_running_out_of_time_never_costs_the_person_their_limits(self):
        """A wake refused for a slow check keeps its message, and the limit is one launch's 30 s; a break would start an
        agent with settings nobody checked, or wait for ever."""
        native = {'sandbox': {'enabled': True}}
        self.helper('slow', settings={'part two': 1}, environment={'SLOW': '1'})
        with self.subTest("the person's settings"):
            self.stand_in(sleep=30)
            with patch.object(native_settings, 'SECONDS', 0.5):
                for mode, operation in (('spawn', None), ('resume', 'wake')):
                    with self.assertRaisesRegex(LaunchRefused, r'\(it ran out of time\), and .* sets sandbox, .*Try again'):
                        self.run_one(self.configure(native_settings=native), mode, operation)
            self.assertFalse(native_settings.proofs().exists() and list(native_settings.proofs().iterdir()))
        with self.subTest('a plugin, after the base passed'):
            self.stand_in()
            self.run_one(self.configure(native_settings=native, inbox_bridge=False))  # proves the plain base only
            real, seen = native_settings._ask, []

            def ask(path, settings, seconds):
                seen.append('part two' in settings)
                if seen[-1]:
                    raise native_settings.TimedOut
                return real(path, settings, seconds)

            with patch.object(native_settings, '_ask', side_effect=ask):
                with self.assertRaisesRegex(LaunchRefused, r'plugin slow \(it ran out of time\), and .* sets sandbox, .*Try again'):
                    self.run_one(self.configure(native_settings=native))
            self.assertEqual(seen, [False, True])  # the base first
            with patch.object(native_settings, '_ask', side_effect=ask), self.assertRaisesRegex(LaunchRefused, 'sets hooks.Stop, '):
                self.run_one(self.configure(native_settings={'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'x'}]}]}}))
        with self.subTest('no time left: no process at all'):
            budget = native_settings.Budget(0)
            with patch.object(native_settings, '_ask') as ask, self.assertRaises(native_settings.TimedOut):
                native_settings.problem(str(self.claude), {'new': 1}, lambda path: (2, 1, 334), budget)
            ask.assert_not_called()
        with self.subTest('several checks share one limit'):
            given, clock = [], iter((0, 20, 20, 25))
            budget = native_settings.Budget(30)
            with patch.object(native_settings.time, 'monotonic', side_effect=lambda: next(clock)):
                for _ in range(2):
                    budget.run(given.append)
            self.assertEqual((given, budget.left), ([30, 10], 5))

    def helper(self, name, *, settings=None, environment=None):
        self.versions = getattr(self, 'versions', 0) + 1
        # Python reuses bytecode of a file with the same size and second: each version has its own size.
        self.write_plugin(name, {'module': 'plugin', 'extends': ['launch'], 'permissions': ['harness.claude']}, {
            'plugin.py': '#' * 97 * self.versions + '\nfrom multiverse.plugins import api\ndef register(mv):\n'
                         "    @mv.launch.contribute('claude')\n    def claude(info):\n"
                         f'        return api.Contribution(environment={environment or {}!r}, claude_settings={settings or {}!r})\n'})
        self.enable(name)
        loader.reset()

    @run_in_process
    def test_a_plugin_never_loosens_the_persons_sandbox_or_the_connection(self):
        """A plugin could open a socket, allow a tool, or turn the mod off through Claude settings; the person would
        see a running agent and no sandbox they set. Their own settings files count as well as the definition. One that
        would is named, and the agent doesn't start: without the plugin it isn't what they turned on."""
        sandbox = {'enabled': True, 'network': {'allowUnixSockets': ['/a.sock', '/b.sock']},
                   'filesystem': {'denyWrite': ['/state']}}
        home = self.work / 'claude-home'
        home.mkdir()
        sources = {
            'the definition': lambda: ({'native_settings': {'sandbox': sandbox}}, None),
            "Claude's user settings": lambda: ({}, home / 'settings.json'),
            'project settings': lambda: ({}, self.workspace / '.claude/settings.json'),
        }
        loosening = {
            'a socket': {'sandbox': {'network': {'allowUnixSockets': ['/c.sock']}}},
            'turned off': {'sandbox': {'enabled': False}}, 'a domain': {'sandbox': {'network': {'allowedDomains': ['x.y']}}},
            'a command outside it': {'sandbox': {'excludedCommands': ['git']}},
            'writes': {'sandbox': {'filesystem': {'allowWrite': ['/']}}}, 'a key nobody knows': {'sandbox': {'newKey': True}},
            'a folder': {'permissions': {'additionalDirectories': ['/']}},
            **{f'the rule {rule}': {'permissions': {'allow': [rule]}} for rule in
               ('Edit(//**)', 'Write(//etc/**)', 'MultiEdit(//etc/**)', 'NotebookEdit(//etc/**)', 'WebFetch(domain:x.y)',
                # Not run, so not proved: a newer Claude may open a sandbox with any of these.
                'Update(//x/**)', 'Edit (//x)', 'edit(//x)', 'Newest', 'Bash (x)', '*',
                # Claude's file tools run outside the sandbox, so they'd write anywhere without asking.
                'Edit', 'Write', 'MultiEdit', 'NotebookEdit',
                # In a terminal they approve a command that asks to leave the sandbox.
                'Bash', 'Bash(*)', 'Bash(echo:*)', 'PowerShell', 'PowerShell(x)', 'Monitor', 'Monitor(x)')},
            **{f'the mode {mode}': {'permissions': {'defaultMode': mode}} for mode in ('acceptEdits', 'bypassPermissions', 'auto', 'plan', 'newMode')},
            'a permission key nobody knows': {'permissions': {'newKey': True}},
            'a denial taken back': {'sandbox': {'filesystem': {'denyWrite': ['!/state']}}},
            'a rule taken back': {'permissions': {'deny': ['Read(!//state/**)']}},
            # A masked file can make the rest of its hidden folder readable.
            'a credential masked': {'sandbox': {'credentials': {'files': [{'path': '/a', 'mode': 'deny'}, {'path': '/b', 'mode': 'mask'}]}}},
            'credentials shown': {'sandbox': {'credentials': {'preset': 'none'}}},
            # "!" may take a denial back here too, and an entry without a name denies nothing.
            'a credential taken back': {'sandbox': {'credentials': {'files': [{'path': ' !/a', 'mode': 'deny'}]}}},
            'a variable taken back': {'sandbox': {'credentials': {'envVars': [{'name': '!TOKEN', 'mode': 'deny'}]}}},
            'a denial of nothing': {'sandbox': {'credentials': {'files': [{'mode': 'deny'}]}}},
            'a switch on': {'sandbox': {'allowAppleEvents': True}}, 'a nested switch on': {'sandbox': {'filesystem': {'disabled': True}}},
        }
        tightening = {
            'more denied': {'sandbox': {'filesystem': {'denyWrite': ['/more'], 'denyRead': ['/key']}}},
            'no way out': {'sandbox': {'allowUnsandboxedCommands': False}}, 'the same': {'sandbox': sandbox},
            'deny and ask': {'permissions': {'deny': ['Bash'], 'ask': ['Edit']}},
            'credentials denied': {'sandbox': {'credentials': {'files': [{'path': '/a', 'mode': 'deny'}], 'envVars': [{'name': 'TOKEN', 'mode': 'deny'}],
                                                               'preset': 'standard'}}},
            'only managed sites and reads': {'sandbox': {'network': {'allowManagedDomainsOnly': True}, 'filesystem': {'allowManagedReadPathsOnly': True}}},
            # As in Claude's sample strict policy.
            'switches off': {'sandbox': {**dict.fromkeys(('enableWeakerNestedSandbox', 'enableWeakerNetworkIsolation', 'allowAppleEvents', 'autoAllowBashIfSandboxed',
                                                          'allowNestedUserNamespaces', 'allowNewRepositories'), False),
                                         'filesystem': {'disabled': False, 'allowGitConfig': False},
                                         'network': {'allowAllUnixSockets': False, 'allowLocalBinding': False}}},
            # Leaving it is allowed already, unless somebody forbids it.
            'commands outside it': {'sandbox': {'allowUnsandboxedCommands': True}},
            **{f'the rule {rule}': {'permissions': {'allow': [rule]}} for rule in
               ('WebFetch', 'WebSearch', 'Read', 'Read(//key)', 'mcp__x__y', 'mcp__x')},
            **{f'the mode {mode}': {'permissions': {'defaultMode': mode}} for mode in ('default', 'dontAsk')},
        }
        for source, make in sources.items():
            settings, path = make()
            if path is not None:
                path.parent.mkdir(exist_ok=True)
                path.write_text(json.dumps({'sandbox': sandbox}))
            for label, offer in (*loosening.items(), *tightening.items()):
                with self.subTest(source=source, offer=label):
                    self.helper('helper', settings=offer, environment={'HELPER': '1'})
                    if label in loosening:
                        self.refused(self.configure(**settings), ['helper'])
                        continue
                    command = self.run_one(self.configure(**settings))
                    self.assertEqual(command.plugins['plugins']['helper'].get('added'), ['claude_settings', 'environment'])
                    if path is None:
                        found = self.settings_of(command)['sandbox']
                        self.assertEqual((found['enabled'], found['network']), (True, {**found['network'], **sandbox['network']}))
            with self.subTest('the mode they have already', source=source):
                theirs = {'sandbox': sandbox, 'permissions': {'defaultMode': 'acceptEdits'}}
                if path is not None:
                    path.write_text(json.dumps(theirs))
                self.helper('helper', settings=loosening['the mode acceptEdits'])
                found = self.run_one(self.configure(**({'native_settings': theirs} if path is None else {})))
                self.assertEqual(found.plugins['plugins']['helper']['state'], 'loaded')
            with self.subTest('leaving the sandbox is forbidden', source=source):
                strict = {**sandbox, 'allowUnsandboxedCommands': False}
                if path is not None:
                    path.write_text(json.dumps({'sandbox': strict}))
                    self.helper('helper', settings=tightening['commands outside it'])
                    self.refused(self.configure(), ['helper'], 'sandbox.allowUnsandboxedCommands')
                for mode in ('acceptEdits', 'bypassPermissions'):  # the file tools would still write without asking
                    self.helper('helper', settings=loosening[f'the mode {mode}'])
                    self.refused(self.configure(**({'native_settings': {'sandbox': strict}} if path is None else {})), ['helper'])
                for rule in ('Bash', 'Bash(git:*)', 'PowerShell', 'Monitor'):
                    self.helper('helper', settings=loosening.get(f'the rule {rule}') or {'permissions': {'allow': [rule]}})
                    self.run_one(self.configure(**({'native_settings': {'sandbox': strict}} if path is None else {})))
                self.helper('helper', settings=loosening['the mode auto'])  # not run, so not proved
                self.refused(self.configure(**({'native_settings': {'sandbox': strict}} if path is None else {})), ['helper'])
            if path is not None:
                path.unlink()
        with self.subTest("an administrator's sandbox counts, whatever the definition says"):
            managed = self.work / 'managed.json'
            managed.write_text(json.dumps({'sandbox': sandbox}))
            with patch.object(native_settings, 'managed_settings_files', return_value=[managed]):
                for native in ({}, {'sandbox': {'enabled': False}}):
                    self.helper('helper', settings=loosening['writes'])
                    self.refused(self.configure(native_settings=native), ['helper'], 'it may open the sandbox set here (sandbox.filesystem.allowWrite)', 'known to keep it closed')
        with self.subTest('the rule or mode is named'):
            for permissions, words in (({'allow': ['WebSearch', 'Grep', 'Bash']}, '(permissions.allow: Grep, permissions.allow: Bash)'),
                                       ({'allow': [f'Newest{n}' for n in range(200)]}, '(permissions.allow: Newest0, permissions.allow: Newest1, permissions.allow: Newest2, and 197 more)'),
                                       ({'allow': ['Grep', 'Agent', 'Task']}, '(permissions.allow: Grep, permissions.allow: Agent, permissions.allow: Task)'),
                                       ({'additionalDirectories': [f'/{n}' for n in range(5)], 'allow': ['Grep']}, '(permissions.additionalDirectories, permissions.allow: Grep)'),
                                       ({'defaultMode': 'plan'}, 'permissions.defaultMode: plan'),
                                       ({'allow': ['Edit(//x)', 'Agent']}, 'permissions.allow: Edit(//x)'), ({'allow': ['Newest(' + 'x' * 200 + ')']}, '(permissions.allow)'),
                                       ({'additionalDirectories': ['/']}, '(permissions.additionalDirectories)'), ({'newKey': True}, '(permissions.newKey)')):
                self.helper('helper', settings={'permissions': permissions})
                self.refused(self.configure(native_settings={'sandbox': sandbox}), ['helper'], f'it may open the sandbox set here', words)
            self.assertEqual(native_settings.opens({'permissions': {'allow': ['Grep', 'Agent']}}, {'sandbox': sandbox}), ['permissions.allow'])
            self.helper('helper', settings={'sandbox': sandbox})
            self.helper('other', settings={'permissions': {'allow': ['WebSearch', 'Grep']}})
            with self.assertRaisesRegex(LaunchRefused, 'permissions.allow: Grep'):
                self.run_one(self.configure())
            self.helper('other', settings={'permissions': {'allow': [f'Newest{n}' for n in range(200)]}})
            with self.assertRaisesRegex(LaunchRefused, re.escape('(permissions.allow: Newest0, permissions.allow: Newest1, permissions.allow: Newest2, and 197 more)')):
                self.run_one(self.configure())
            self.helper('other', settings={'permissions': {'additionalDirectories': [f'/{n}' for n in range(5)], 'allow': ['Grep']}})
            with self.assertRaisesRegex(LaunchRefused, re.escape('(permissions.additionalDirectories, permissions.allow: Grep)')):
                self.run_one(self.configure())
            self.helper('other', settings={'permissions': {'allow': [f'Newest{n}' for n in range(3)]}})
            with self.assertRaisesRegex(LaunchRefused, re.escape('permissions.allow: Newest2)')):
                self.run_one(self.configure())
            self.enable('other', False)
        with self.subTest('a rule that takes another back, without a sandbox too'):
            self.helper('helper', settings=loosening['a rule taken back'])
            self.refused(self.configure(), ['helper'])
        with self.subTest('a settings file that cannot be read: only what can loosen a sandbox refuses'):
            (home / 'settings.json').write_text('{')
            for offer in (loosening['a socket'], loosening['the rule Edit(//**)'], tightening['the rule WebSearch'], tightening['commands outside it']):
                self.helper('helper', settings=offer)
                self.refused(self.configure(), ['helper'], f"cannot be read from {home / 'settings.json'}")
            for label, offer in (('a hook', {'hooks': {'Stop': []}}), ('deny', tightening['deny and ask'])):
                self.helper('helper', settings=offer)
                self.assertEqual(self.run_one(self.configure()).plugins['plugins']['helper']['state'], 'loaded', label)
            (home / 'settings.json').unlink()
        with self.subTest('without a sandbox of theirs, a plugin may bring its own'):
            self.helper('helper', settings={'sandbox': sandbox, 'permissions': {'allow': ['Read(//x)']}})
            self.assertEqual(self.settings_of(self.run_one(self.configure()))['sandbox'], sandbox)
            # What is in force already opens nothing more, and an entry that isn't text is never safe.
            self.helper('helper', settings={'permissions': {'allow': ['Edit(//a/**)']}})
            native = {'sandbox': sandbox, 'permissions': {'allow': ['Edit(//a/**)', 'Edit(//b/**)']}}
            self.assertEqual(self.run_one(self.configure(native_settings=native)).plugins['plugins']['helper']['state'], 'loaded')
            self.assertEqual(native_settings.opens({'permissions': {'allow': [5]}}, {'sandbox': sandbox}), ['permissions.allow'])
            # Theirs may hold only details, with the sandbox not turned on: turning it on is stricter.
            self.helper('helper', settings={'sandbox': {'enabled': True}})
            self.assertTrue(self.settings_of(self.run_one(self.configure(native_settings={'sandbox': {'filesystem': {'denyRead': ['/x']}}})))['sandbox']['enabled'])
            self.helper('helper', settings={'sandbox': sandbox, 'permissions': {'allow': ['Read(//x)']}})
        with self.subTest('two plugins: what is denied adds up'):
            self.helper('other', settings={'sandbox': {'filesystem': {'denyWrite': ['/else']}}})
            self.assertEqual(self.settings_of(self.run_one(self.configure()))['sandbox']['filesystem'], {'denyWrite': ['/state', '/else']})
            self.enable('other', False)
        with self.subTest("one plugin never opens another's sandbox: refused, naming both; the rest starts beside it"):
            box = {**sandbox, 'allowUnsandboxedCommands': False}
            shell = {label: offer for label, offer in loosening.items() if label.startswith(('the rule Bash', 'the rule PowerShell', 'the rule Monitor'))
                     and label != 'the rule Bash (x)'}
            opening = {**{label: offer for label, offer in loosening.items() if 'mode' not in label and label not in shell
                          and label not in ('a rule taken back', 'the rule Edit (//x)', 'the rule Bash (x)')},  # refused for itself
                       **{f'{label}, where leaving is allowed': offer for label, offer in shell.items()},
                       'commands outside it': tightening['commands outside it'],
                       **{f'{label}{where}': loosening[label] for label in ('the mode acceptEdits', 'the mode bypassPermissions') for where in ('', ', where leaving is allowed')},
                       'auto mode, where leaving is allowed': loosening['the mode auto']}
            harmless = {'a hook': {'hooks': {'PreCompact': [{'hooks': [{'type': 'command', 'command': 'guard'}]}]}},
                        'its own tool': {'permissions': {'allow': ['mcp__x__y', 'Read(//key)', 'Bash(ls:*)']}},
                        **{f'{label}, where leaving is forbidden': offer for label, offer in shell.items()},
                        **{f'{label}, where leaving is allowed': tightening[label] for label in ('the rule WebSearch', 'the mode dontAsk')},
                        'the same': {'sandbox': box}, 'part of it': {'sandbox': {'network': sandbox['network']}},
                        **{label: offer for label, offer in tightening.items() if label not in ('the same', 'commands outside it')}}
            self.enable('helper', False)
            for first, second in (('one', 'two'), ('two', 'one')):
                for label, offer in (*opening.items(), *harmless.items())[::1 if first == 'one' else 9]:
                    with self.subTest(offer=label, first=first):
                        self.helper(first, settings={'sandbox': sandbox if 'allowed' in label else box})
                        self.helper(second, settings=offer)
                        if label in opening:
                            with self.assertRaises(LaunchRefused) as refused:
                                self.run_one(self.configure())
                            for name in ('one', 'two'):
                                self.assertIn(f'plugins disable {name}', str(refused.exception))
                        else:
                            states = self.run_one(self.configure()).plugins['plugins']
                            self.assertEqual({states[name]['state'] for name in ('one', 'two')}, {'loaded'}, states)
                        self.enable(first, False)
                        self.enable(second, False)
            # One that turns no sandbox on sets no limits, whatever another adds.
            self.helper('one', settings={'sandbox': {'filesystem': {'denyWrite': ['/x']}}})
            self.helper('two', settings={'permissions': {'additionalDirectories': ['/']}})
            states = self.run_one(self.configure()).plugins['plugins']
            self.assertEqual({states[name]['state'] for name in ('one', 'two')}, {'loaded'})
            # What the person allows already opens nothing more.
            (home / 'settings.json').write_text(json.dumps({'permissions': {'additionalDirectories': ['/mine']}}))
            self.helper('one', settings={'sandbox': box})
            self.helper('two', settings={'permissions': {'additionalDirectories': ['/mine']}})
            self.run_one(self.configure())
            (home / 'settings.json').unlink()
            self.enable('one', False)
            self.enable('two', False)
        with self.subTest("a plugin never changes the provider of the launch's model"):
            for offer in ({'environment': {'CLAUDE_CODE_USE_BEDROCK': '1'}}, {'settings': {'env': {'CLAUDE_CODE_USE_VERTEX': 'true'}}}):
                self.helper('two', **offer)
                self.refused(self.configure(), ['two'], "would change the provider of this launch's model", model='sonnet')
                self.assertEqual(self.run_one(self.configure()).plugins['plugins']['two']['state'], 'loaded')
            self.helper('two', environment={'CLAUDE_CODE_USE_BEDROCK': '1'})
            found = self.run_one(self.configure(env={'CLAUDE_CODE_USE_BEDROCK': '1'}), model='sonnet').plugins['plugins']['two']
            self.assertEqual(found['state'], 'loaded')
            self.enable('two', False)
        with self.subTest('never the connection'):
            for offer in ({'disableAllHooks': True}, {'enabledPlugins': {'multiverse@inline': False}},
                          {'crossSessionInbound': 'hold'}, {'env': {'CLAUDE_CODE_SAFE_MODE': '1'}}, {'permissions': {'deny': ['Bash(']}}):
                self.helper('helper', settings=offer)
                self.refused(self.configure(), ['helper'])
            self.helper('helper', environment={'CLAUDE_CODE_SIMPLE': '1'})
            self.refused(self.configure(), ['helper'])
        with self.subTest('a bad plugin is named beside two that are bad only together'):
            self.helper('helper', settings={'hooks': {'PreCompact': [{'hooks': [{'type': 'command', 'command': 'x'}]}]}})
            self.helper('other', settings={'statusLine': {'no hooks': 1}})
            self.helper('bad', settings={'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'refused'}]}]}})
            self.refused(self.configure(), ['bad', 'helper', 'other'], 'helper and other', 'together')
            self.enable('other', False)
            loader.reset()
            self.refused(self.configure(), ['bad'])

    def test_secondbrains_own_settings_hold_with_and_without_its_plugin(self):
        """SecondBrain's sandbox is the feature's first user: it must hold in every kind of launch, whether its plugin
        sends the same settings, more, or is not there; a break would leave its signing key readable."""
        text = FIXTURE.read_text().replace('{fixture_home}', str(self.work)).replace('{link_socket}', '/link.sock')
        fixture = json.loads(text.replace('{standin_socket}', '/standin.sock'))
        wider = json.loads(json.dumps(fixture))
        wider['sandbox']['network']['allowUnixSockets'].append('/third.sock')
        for policy in (None, True, False):
            for mode, operation in (('spawn', None), ('resume', None), ('resume', 'wake')):
                for plugin in ('none', 'equal', 'wider'):
                    with self.subTest(policy=policy, mode=mode, operation=operation, plugin=plugin):
                        if plugin != 'none':
                            self.helper('secondbrain', settings=fixture if plugin == 'equal' else wider, environment={'SB': '1'})
                        adapter = self.configure(native_settings=fixture, args=['--dangerously-skip-permissions'],
                                                 **({} if policy is None else {'inbox_bridge': policy}))
                        if plugin == 'wider' and policy is not False:  # a plain launch takes no plugin's Claude settings
                            self.refused(adapter, ['secondbrain'], mode=mode, operation=operation)
                            self.enable('secondbrain', False)
                            loader.reset()
                            continue
                        command = self.run_one(adapter, mode, operation)
                        found = self.settings_of(command)
                        self.assertEqual(found['sandbox']['network'], fixture['sandbox']['network'])
                        self.assertTrue(found['sandbox']['enabled'])
                        for path in fixture['sandbox']['filesystem']['denyWrite']:
                            self.assertIn(path, found['sandbox']['filesystem']['denyWrite'])
                        for rule in fixture['permissions']['deny']:
                            self.assertIn(rule, found['permissions']['deny'])
                        self.assertEqual(command.plugins['native_settings']['sha256'], api.native_settings_hash(fixture))
                        if plugin != 'none':
                            kept = plugin == 'equal' and policy is not False
                            self.assertEqual('SB' in command.environment, kept)
                        self.enable('secondbrain', False) if plugin != 'none' else None
                        loader.reset()
        with self.subTest('its plugin alone keeps its sandbox, as today'):
            self.helper('secondbrain', settings=fixture)
            command = self.run_one(self.configure())
            self.assertEqual(self.settings_of(command)['sandbox'], fixture['sandbox'])
            self.assertNotIn('native_settings', command.plugins)

    def test_a_plugin_whose_claude_folder_is_not_a_claude_plugin_stops_the_agent(self):
        """Claude would get a folder it can't load, and the person would think the plugin is on."""
        def plugin(make):
            self.versions = getattr(self, 'versions', 0) + 1
            directory = self.write_plugin('guard', {'module': 'plugin', 'extends': ['launch'], 'permissions': ['harness.claude'], 'harnesses': {'claude': [{'dir': 'claude'}]}},
                              {'plugin.py': '#' * self.versions + '\nfrom multiverse.plugins import api\ndef register(mv):\n'
                                            "    @mv.launch.contribute('claude')\n    def claude(info):\n        return api.Contribution(environment={'G': '1'})\n",
                               'claude/commands/hello.md': 'Say hello.'})
            manifest = directory / 'claude/.claude-plugin/plugin.json'
            if manifest.parent.is_file():  # the last row's
                manifest.parent.unlink()
                manifest.parent.mkdir()
            manifest.rmdir() if manifest.is_dir() else manifest.unlink(missing_ok=True)
            manifest.parent.mkdir(exist_ok=True)
            make(manifest)
            self.enable('guard')
            loader.reset()
            return manifest
        for label, make in (('a name', lambda path: path.write_text('{"name": "guard"}')), ('none, which Claude names after its folder', lambda path: None)):
            with self.subTest(label):
                manifest = plugin(make)
                command = self.run_one(self.configure())
                self.assertIn(str(manifest.parent.parent), command.argv)
                self.assertEqual(command.proved_plugins, ('guard',))
        for label, make in (('broken', lambda path: path.write_text('{"name": ')), ('without a name', lambda path: path.write_text('{}')),
                            ('a list', lambda path: path.write_text('[]')), ('a folder', Path.mkdir), ('a pipe', os.mkfifo), ('in a folder that is a file', lambda path: (path.parent.rmdir(), path.parent.write_text('')))):
            for mode, operation in (('spawn', None), ('resume', 'wake')):
                with self.subTest(label, mode=operation or mode):
                    manifest = plugin(make)
                    self.refused(self.configure(), ['guard'], str(manifest), mode=mode, operation=operation)
        for label, make in (('its folder is missing', lambda folder: None), ('its folder is a file', lambda folder: folder.write_text(''))):
            for required in (False, True):
                with self.subTest(label, required=required):
                    folder = plugin(lambda path: None).parent.parent
                    shutil.rmtree(folder)
                    make(folder)
                    plugins_tool.run(self.root, plugin_action='require', name='guard', off=not required)
                    self.refused(self.configure(), ['guard'], f'its Claude folder {folder} is missing, or is not a folder')
                    if folder.is_file():
                        folder.unlink()
                    folder.mkdir()
        with self.subTest('a plain launch, which gives Claude no plugin folder'):
            self.assertNotIn('--plugin-dir', self.run_one(self.configure(inbox_bridge=False)).argv)

    def test_plugins_that_share_a_claude_name_stop_the_agent(self):
        """Claude runs only one of two plugins with one name, so an enabled plugin would be left out without a word:
        the user's rule is that the agent then doesn't start. mv2's own mod counts as one of them."""
        def plugin(name, manifest, folder='claude'):
            self.versions = getattr(self, 'versions', 0) + 1
            files = {'plugin.py': '#' * self.versions + '\nfrom multiverse.plugins import api\ndef register(mv):\n'
                                  "    @mv.launch.contribute('claude')\n    def claude(info):\n        return api.Contribution(environment={'G': '1'})\n",
                     f'{folder}/commands/hello.md': 'Say hello.', **({f'{folder}/.claude-plugin/plugin.json': json.dumps(manifest)} if manifest else {})}
            for old in (self.plugins_dir / name).glob('*'):
                shutil.rmtree(old) if old.is_dir() else old.unlink()
            directory = self.write_plugin(name, {'module': 'plugin', 'extends': ['launch'], 'permissions': ['harness.claude'],
                                                 'harnesses': {'claude': [{'dir': folder}]}}, files)
            if not manifest:
                shutil.rmtree(directory / folder / '.claude-plugin', ignore_errors=True)
            self.enable(name)
            loader.reset()
        fix = 'Rename one (the name in its .claude-plugin/plugin.json, or its folder\'s when it has none), or turn one of them off'
        rows = [  # (the second plugin: its manifest and folder, whether the agent starts)
            ('both without a manifest, in folders of one name', None, 'claude', False),
            ('one name in both manifests', {'name': 'guard'}, 'claude', False),
            ("its manifest uses the first one's folder name", {'name': 'claude'}, 'tools', False),
            ('another name', None, 'tools', True),
            ('another name in its manifest', {'name': 'other'}, 'claude', True),
        ]
        for label, manifest, folder, starts in rows:
            for required in (False, True):
                with self.subTest(label, required=required):
                    plugin('guard', {'name': 'guard'} if manifest == {'name': 'guard'} else None)
                    plugin('other', manifest, folder)
                    plugins_tool.run(self.root, plugin_action='require', name='guard', off=not required)
                    if starts:
                        command = self.run_one(self.configure())
                        self.assertEqual([name for name in ('guard', 'other') if name in command.proved_plugins], ['guard', 'other'])
                    else:  # the later name is refused, and its reason names the earlier one
                        self.refused(self.configure(), ['other'], "as plugin guard's does, and Claude runs only one of them", fix)
        plugins_tool.run(self.root, plugin_action='require', name='guard', off=True)
        with self.subTest('three of one name: each later one names the first'):
            for name in ('guard', 'other', 'extra'):
                plugin(name, None)
            with self.assertRaises(plugin_harness.BrokenPlugins) as caught:
                self.run_one(self.configure())
            self.assertEqual(sorted(caught.exception.broken), ['guard', 'other'])
            self.assertTrue(all("as plugin extra's does" in why for why in caught.exception.broken.values()))
            self.enable('extra', False)
        mod = json.loads((MOD / '.claude-plugin/plugin.json').read_text())['name']
        for label, manifest, folder in (('named like mv2\'s mod in its manifest', {'name': mod}, 'claude'), ("in a folder named like mv2's mod", None, mod)):
            self.enable('other', False)
            plugin('guard', manifest, folder)
            with self.subTest(label):
                self.refused(self.configure(), ['guard'], "as mv2's own mod does", 'Rename it (the name in its .claude-plugin/plugin.json')
            with self.subTest(label, plain=True):  # a plain launch has no mod and takes no plugin folder
                self.assertNotIn('--plugin-dir', self.run_one(self.configure(inbox_bridge=False)).argv)
        with self.subTest("two of one plugin's own folders with one name"):
            self.enable('guard', False)
            for old in (self.plugins_dir / 'other').glob('*'):
                shutil.rmtree(old) if old.is_dir() else old.unlink()
            self.write_plugin('other', {'module': 'plugin', 'extends': ['launch'], 'permissions': ['harness.claude'],
                                        'harnesses': {'claude': [{'dir': 'a/claude'}, {'dir': 'b/claude'}]}},
                              {'plugin.py': 'def register(mv):\n    pass\n', 'a/claude/commands/x.md': 'x', 'b/claude/commands/y.md': 'y'})
            self.enable('other')
            loader.reset()
            self.refused(self.configure(), ['other'], 'b/claude has the name claude in Claude, as its folder', 'a/claude does')
            self.enable('other', False)
        with self.subTest('two folders that are missing stop the agent, which names both, before any name is compared'):
            for name in ('guard', 'other'):
                plugin(name, None)
                shutil.rmtree(self.plugins_dir / name / 'claude')
            self.refused(self.configure(), ['guard', 'other'], 'is missing, or is not a folder')
        with self.subTest("the proof still doesn't prove a plugin that shares its name"):
            folder = self.work / 'shared'
            for name in ('a', 'b'):
                (folder / name / 'claude/.claude-plugin').mkdir(parents=True, exist_ok=True)
                (folder / name / 'claude/.claude-plugin/plugin.json').write_text(json.dumps({'name': 'one'}))
            offers = [SimpleNamespace(name=name, whole=True, problems=(), unfit=(), overridden=(), environment={}, claude_settings={},
                                      claude_plugin_dirs=(str(folder / name / 'claude'),)) for name in ('a', 'b')]
            argv = ['claude', '--settings', '{}', *(word for o in offers for word in ('--plugin-dir', o.claude_plugin_dirs[0]))]
            proved, why = claude_proof.explain(argv, {}, offers, in_force=lambda settings: {})
            self.assertEqual(proved, ())
            self.assertEqual(why['a'], 'it shares its name in Claude with b, which may run only one. Rename one, or mv2 plugins disable b')

    def test_a_plugin_is_proved_only_when_all_of_it_is_in_the_finished_command(self):
        """A required plugin, such as one that sets a sandbox, must never be called present when a part of it is not:
        the agent would start without its limits, and nothing on the screen would show it."""
        guard = {'sandbox': {'enabled': True, 'filesystem': {'denyWrite': ['/state']}},
                 'hooks': {'PreToolUse': [{'hooks': [{'type': 'command', 'command': 'guard'}]}]}}

        def plugin(name, native=None, claude=({'dir': 'claude'},), problem=None, **offer):
            self.versions = getattr(self, 'versions', 0) + 1
            added = {'environment': {'GUARD': '1'}, 'claude_settings': guard, 'problem': problem, **offer}
            self.write_plugin(name, {'module': 'plugin', 'extends': ['launch'], 'permissions': ['harness.claude'],
                                     **({'harnesses': {'claude': list(claude)}} if claude else {})}, {
                'plugin.py': '#' * self.versions + '\nfrom multiverse.plugins import api\ndef register(mv):\n'
                             "    @mv.launch.contribute('claude')\n    def claude(info):\n"
                             f'        return api.Contribution(**{added!r})\n',
                'claude/.claude-plugin/plugin.json': json.dumps({'name': native or name}),
                'newer/.claude-plugin/plugin.json': json.dumps({'name': native or name})})
            self.enable(name)
            loader.reset()

        plugin('guard')
        for policy in (None, True):
            for mode, operation in (('spawn', None), ('resume', None), ('resume', 'wake')):
                with self.subTest('all of it', policy=policy, mode=mode, operation=operation):
                    command = self.run_one(self.configure(**({} if policy is None else {'inbox_bridge': policy})), mode, operation)
                    self.assertEqual(command.proved_plugins, ('guard',))
                    self.assertNotIn('offers', command.plugins)
        for label, settings in (('plain', {'inbox_bridge': False}), ('fell back to plain', {'args': ['--safe-mode']})):
            with self.subTest(label):
                self.assertEqual(self.run_one(self.configure(**settings)).proved_plugins, ())  # so a required one refuses
                plugin('guard', claude=(), claude_settings={})  # only a variable, which a plain launch passes too
                command = self.run_one(self.configure(**settings))
                self.assertEqual((command.environment['GUARD'], command.proved_plugins), ('1', ()))
                plugin('guard')
        with self.subTest('no plugins'), patch.dict(os.environ, {'MV2_PLUGINS': 'off'}):
            self.assertEqual(self.run_one(self.configure()).proved_plugins, ())
        with self.subTest('beside the settings of a person and another plugin'):
            self.helper('other', settings={'hooks': {'PreToolUse': [{'hooks': [{'type': 'command', 'command': 'else'}]}]}})
            command = self.run_one(self.configure(native_settings={'permissions': {'deny': ['Bash(x:*)']}, 'hooks': {'Stop': []}}))
            self.assertEqual(command.proved_plugins, ('guard', 'other'))
            self.enable('other', False)
        for label, change in (('a problem of its own', {'problem': 'cannot work'}), ('turns off hooks', {'claude_settings': {'disableAllHooks': True}})):
            with self.subTest(label):
                plugin('guard', **change)
                self.refused(self.configure(), ['guard'])
        for label, change in (('one of its folders does not fit', {'claude': ({'dir': 'claude'}, {'dir': 'newer', 'min_version': '9.0.0'})}),
                              ('it adds nothing', {'claude': (), 'environment': {}, 'claude_settings': {}})):
            with self.subTest(label):
                plugin('guard', **change)
                self.assertEqual(self.run_one(self.configure()).proved_plugins, ())
        with self.subTest('another plugin takes its name in Claude, which may run only one: the agent does not start'):
            plugin('guard')
            plugin('also', native='guard', environment={}, claude_settings={})
            self.refused(self.configure(), ['guard'], "as plugin also's does")
            self.enable('also', False)

        plugin('guard')
        with patch.object(claude_proof, "explain", side_effect=claude_proof.explain) as asked:
            adapter = self.configure()
            command = self.run_one(adapter)
        argv, environment, offers, unchecked, in_force, _ = asked.call_args.args
        offers = list(offers)
        self.assertEqual(unchecked, {})
        self.assertEqual(argv, command.argv)
        final = adapter.finalize_launch_argv(command, tmux_socket='/real.sock')
        self.assertIn('/real.sock', ' '.join(final))
        self.assertEqual(claude_proof.proved(final, environment, offers), ('guard',))
        settings = self.settings_of(command)
        at = argv.index('--settings') + 1

        def changed(path, value):
            found = json.loads(json.dumps(settings))
            holder = found
            for key in path[:-1]:
                holder = holder[key]
            if value is None:
                del holder[path[-1]]
            else:
                holder[path[-1]] = value
            return (*argv[:at], json.dumps(found), *argv[at + 1:])

        folder = [n for n, word in enumerate(argv) if word == '--plugin-dir'][-1]
        later = argv.index('--')
        for label, words, variables in (
                ('a setting', changed(('sandbox', 'enabled'), None), environment),
                ('its value', changed(('sandbox', 'enabled'), 1), environment),
                ('a list entry', changed(('sandbox', 'filesystem', 'denyWrite'), ['/other']), environment),
                ('a hook', changed(('hooks', 'PreToolUse'), []), environment),
                ('all settings', (*argv[:at - 1], *argv[at + 1:]), environment),
                ('later settings win', (*argv[:later], '--settings', '{}', *argv[later:]), environment),
                ('later settings win, joined', (*argv[:later], '--settings={}', *argv[later:]), environment),
                ('its folder', (*argv[:folder], *argv[folder + 2:]), environment),
                ('its variable', argv, {}), ("the variable's value", argv, {**environment, 'GUARD': '2'}),
                ('the variable inside the session', changed(('env', 'GUARD'), '2'), environment)):
            with self.subTest('missing: ' + label):
                self.assertEqual(claude_proof.proved(words, variables, offers), ())
        with self.subTest('missing: an item mv2 or the person already sets'):
            part = replace(offers[0], overridden=({'key': 'x', 'by': 'mv2'},))
            self.assertEqual(claude_proof.proved(argv, environment, [part]), ())
        with self.subTest('a first message that looks like a flag changes nothing'):
            self.assertEqual(claude_proof.proved((*argv, '--settings'), environment, offers), ('guard',))
        with self.subTest('settings Claude has not checked prove none, and a plugin without settings stays proved'):
            self.assertEqual(claude_proof.proved(argv, environment, offers, {'other': 'it ran out of time'}), ())
            bare = replace(offers[0], claude_settings={})
            self.assertEqual(claude_proof.proved(argv, environment, [bare], {'other': 'it ran out of time'}), ('guard',))
            self.stand_in(broken=True)
            plugin('guard', claude_settings={'hooks': {'PreCompact': guard['hooks']['PreToolUse']}})
            self.assertEqual(self.run_one(self.configure()).proved_plugins, ())
            self.assertEqual(self.run_one(self.configure(native_settings={'outputStyle': 'Explanatory'})).proved_plugins, ())
            self.stand_in()
            self.assertEqual(self.run_one(self.configure()).proved_plugins, ('guard',))
            plugin('guard')
        home = self.work / 'claude-home'
        home.mkdir(exist_ok=True)
        (self.workspace / '.claude').mkdir(exist_ok=True)
        files = {'user': home / 'settings.json', 'project': self.workspace / '.claude/settings.json',
                 'local': self.workspace / '.claude/settings.local.json', 'managed': self.work / 'managed.json'}
        switches = {'every hook': {'disableAllHooks': True}, 'its folder': {'enabledPlugins': {'guard@inline': False}},
                    'its variable': {'env': {'GUARD': '2'}}}
        with patch.object(native_settings, 'managed_settings_files', return_value=[files['managed']]):
            for where, path in files.items():
                for label, content in (*switches.items(), *([('only managed hooks', {'allowManagedHooksOnly': True})] if where == 'managed' else ())):
                    with self.subTest('switched off: ' + label, where=where):
                        path.write_text(json.dumps(content))
                        if content.get('disableAllHooks'):  # mv2's own part of Claude is off too
                            self.refused(self.configure(), ['guard'], f'{path}: disableAllHooks')
                        else:
                            self.assertEqual(self.run_one(self.configure()).proved_plugins, ())
                        path.unlink()
            plugin('guard', claude_settings={'hooks': {'PreCompact': guard['hooks']['PreToolUse']}})  # nothing else leaves this one out
            for where, path in files.items():
                for text in ('{', '[]', '{"env": 5}'):
                    with self.subTest('a file that cannot be read', where=where, text=text):
                        path.write_text(text)
                        command = self.run_one(self.configure())
                        self.assertEqual((command.plugins['plugins']['guard']['state'], command.proved_plugins), ('loaded', ()))
                        path.unlink()
            plugin('guard')
            for label, content in (('the same variable', {'env': {'GUARD': '1'}}), ('hooks left on', {'disableAllHooks': False}),
                                   ('another plugin off', {'enabledPlugins': {'other@inline': False}})):
                with self.subTest('not switched off: ' + label):
                    files['project'].write_text(json.dumps(content))
                    self.assertEqual(self.run_one(self.configure()).proved_plugins, ('guard',))
            files['project'].write_text(json.dumps({'disableAllHooks': True}))
            with self.subTest('the harness turns hooks on again, which Claude follows'):
                self.assertEqual(self.run_one(self.configure(native_settings={'disableAllHooks': False})).proved_plugins, ('guard',))
            with self.subTest('a status line goes with the hooks'):
                plugin('guard', claude=(), claude_settings={'statusLine': {'type': 'command', 'command': 'x'}})
                self.refused(self.configure(), ['guard'], 'disableAllHooks')
            with self.subTest('a plugin without hooks or folder'):
                plugin('guard', claude=(), claude_settings={'permissions': {'deny': ['Bash']}})
                self.refused(self.configure(), ['guard'], 'disableAllHooks')  # its settings need the connection
                files['project'].write_text('{}')
                self.assertEqual(self.run_one(self.configure()).proved_plugins, ('guard',))
                for content in ({'allowManagedPermissionRulesOnly': True}, {'sandbox': {'network': {'allowManagedDomainsOnly': True}}}):
                    files['managed'].write_text(json.dumps(content))
                    self.assertEqual(self.run_one(self.configure()).proved_plugins, ())
            files['project'].unlink()
            for label, content, proved in (
                    ('its mode', {'permissions': {'defaultMode': 'plan'}}, ()), ('its variable', {'env': {'INSIDE': '2'}}, ()),
                    ('another kind of value', {'permissions': 5}, ()), ('the same', {'permissions': {'defaultMode': 'acceptEdits'}}, ('guard',)),
                    ('more denied', {'permissions': {'deny': ['Edit']}}, ('guard',)), ('something else', {'model': 'x'}, ('guard',))):
                with self.subTest('the managed file wins: ' + label):
                    plugin('guard', claude=(), environment={}, claude_settings={'permissions': {'deny': ['Bash'], 'defaultMode': 'acceptEdits'}, 'env': {'INSIDE': '1'}})
                    files['managed'].write_text(json.dumps(content))
                    self.assertEqual(self.run_one(self.configure()).proved_plugins, proved)
            for label, settings, content, proved in (
                    ('a list that replaces', {'availableModels': ['haiku']}, {'availableModels': ['sonnet']}, ()),
                    ('a list that replaces, the same', {'availableModels': ['haiku']}, {'availableModels': ['haiku']}, ('guard',)),
                    ('a list the docs say nothing about', {'sandbox': {'network': {'allowUnixSockets': ['/a']}}}, {'sandbox': {'network': {'allowUnixSockets': ['/b']}}}, ()),
                    ('hooks add up', {'hooks': guard['hooks']}, {'hooks': {'PreToolUse': []}}, ('guard',)),
                    *((f'{key} adds up', {'permissions': {key: ['Bash'] if key != 'additionalDirectories' else ['/a']}}, {'permissions': {key: ['Edit'] if key != 'additionalDirectories' else ['/b']}}, ('guard',))
                      for key in ('allow', 'ask', 'deny', 'additionalDirectories')),
                    *((f'{key} adds up', {'sandbox': {'filesystem': {key: ['/a']}}}, {'sandbox': {'filesystem': {key: ['/b']}}}, ('guard',))
                      for key in ('allowRead', 'allowWrite', 'denyRead', 'denyWrite'))):
                with self.subTest('managed lists: ' + label):
                    offer = replace(offers[0], claude_settings=settings, environment={}, claude_plugin_dirs=())
                    words = (*argv[:at], json.dumps(settings), *argv[at + 1:])
                    in_managed = {'managed': [content]}
                    self.assertEqual(claude_proof.proved(words, {}, [offer], {}, lambda settings: in_managed), proved)
            files['project'].write_text('{}')
            files['managed'].unlink()
            files['project'].unlink()
        plugin('guard')
        with self.subTest('its folder has no manifest, so Claude names it after the folder'):
            Path(argv[folder + 1], '.claude-plugin/plugin.json').unlink()
            self.assertEqual(claude_proof.proved(argv, environment, offers), ('guard',))
        with self.subTest('its folder is gone'):
            shutil.rmtree(argv[folder + 1])
            self.assertEqual(claude_proof.proved(argv, environment, offers), ())

    def test_a_refusal_and_doctor_say_why_a_required_plugin_is_not_proved(self):
        """Without the reason a person sees only that no agent starts; every text names the file or the part, and no
        reason may hold a value, since launch records are read by other agents."""
        folder = self.work / 'guard'
        (folder / '.claude-plugin').mkdir(parents=True)
        (folder / '.claude-plugin/plugin.json').write_text('{"name": "guard-in-claude"}')
        offer = Offer('guard', environment={'GUARD': 'secret'}, claude_settings={'hooks': {'Stop': [1]}}, claude_plugin_dirs=(str(folder),))
        whole = ('claude', '--settings', json.dumps(offer.claude_settings), '--plugin-dir', str(folder))
        base = {'hooks_off': False, 'managed_only': False, 'plugins': {}, 'env': {}, 'managed': [], 'by': {}}
        rows = {
            'all of it': ({}, {}, None), 'its own problem': ({'offer': replace(offer, problems=('it needs a key',))}, {}, 'it needs a key'),
            'does not fit': ({'offer': replace(offer, unfit=('needs Claude 9',))}, {}, 'needs Claude 9'),
            'overridden': ({'offer': replace(offer, overridden=({'key': 'x'},))}, {}, 'already sets part of it'),
            'nothing': ({'offer': Offer('guard')}, {}, 'adds nothing'), 'not checked': ({'unchecked': {'x': native_settings.LATE}}, {}, f'({native_settings.LATE}). Try again'),
            'crashed': ({'unchecked': {'x': f'it exited with 1 {native_settings.EMPTY_HOME}'}}, {}, 'set settings.executable to Claude itself'),
            'later settings': ({'argv': (*whole, '--settings', '{}')}, {}, 'a later --settings'),
            'hooks off': ({}, {'hooks_off': True, 'by': {'hooks_off': '/p/settings.json'}}, 'disableAllHooks in /p/settings.json'),
            'plugin off': ({}, {'plugins': {'guard-in-claude@inline': False}, 'by': {('plugins', 'guard-in-claude@inline'): '/u.json'}}, 'enabledPlugins in /u.json'),
            'only managed': ({}, {'managed_only': True}, 'allow only their own'), 'managed differs': ({}, {'managed': [{'hooks': 5}]}, 'managed settings change'),
            'variable changed': ({}, {'env': {'GUARD': 'other-secret'}, 'by': {('env', 'GUARD'): '/l.json'}}, '/l.json changes its variable GUARD'),
            'variable gone': ({'environment': {}}, {}, 'variable GUARD is not'), 'setting gone': ({'argv': ('claude', '--settings', '{}', *whole[3:])}, {}, 'part of its Claude settings'),
            'folder gone': ({'argv': whole[:3]}, {}, 'one of its Claude folders'), 'unreadable': ({}, None, '/broken.json cannot be read')}
        for label, (change, off, reason) in rows.items():
            with self.subTest(label):
                names, why = claude_proof.explain(change.get('argv', whole), change.get('environment', {'GUARD': 'secret'}), [change.get('offer', offer)],
                                                  change.get('unchecked', {}), lambda settings: None if off is None else {**base, **off}, lambda: '/broken.json')
                self.assertEqual(names, () if reason else ('guard',))
                self.assertEqual(list(why), ['guard'] if reason else [])
                self.assertIn(reason or '', why.get('guard', ''))
                self.assertNotIn('secret', why.get('guard', ''))
        home = self.work / 'claude-home'
        home.mkdir(exist_ok=True)
        user = home / 'settings.json'
        hook = {'hooks': {'PreCompact': [{'hooks': [{'type': 'command', 'command': 'x'}]}]}}
        self.helper('helper', settings=hook)
        def doctor_says(**settings):
            adapter = self.configure(**settings)
            before = len(self.asked())
            found = adapter.required_plugin_problem(self.context().check)
            self.assertEqual(len(self.asked()), before)  # nothing is started
            return found
        with self.subTest('nothing in the way'):
            self.assertIsNone(doctor_says())
            self.assertEqual(self.run_one(self.configure()).plugin_proof_problems, {})
        with self.subTest('a file turns hooks off'):
            user.write_text('{"disableAllHooks": true}')
            self.assertIn(f'disableAllHooks in {user}', doctor_says())
            self.refused(self.configure(), ['helper'], f'{user}: disableAllHooks')
        for text in ('{', '[]', '{"env": 5}', '{"enabledPlugins": []}'):
            with self.subTest('a file that cannot be read', text=text):
                user.write_text(text)
                self.assertIn(f'{user} cannot be read', doctor_says())
        user.unlink()
        for label, settings, words in (('no live connection', {'inbox_bridge': False}, 'inbox_bridge is false'), ('a flag', {'args': ['--safe-mode']}, '--safe-mode turns off'),
                                       ('the harness turns hooks off', {'native_settings': {'disableAllHooks': True}}, 'disableAllHooks turns off')):
            with self.subTest(label):
                self.assertIn(words, doctor_says(**settings))
                self.assertIn('Remove it', doctor_says(**settings))
        with self.subTest('a definition that is refused anyway is said once, elsewhere'):
            self.assertIsNone(doctor_says(args=['--print']))
        with self.subTest('a required plugin needs both commands'):
            self.helper('helper', settings={'sandbox': {'enabled': True}})
            user.write_text('{')
            with self.assertRaises(LaunchRefused) as refused:
                self.run_one(self.configure())
            self.assertNotIn('required here', str(refused.exception))
            with patch.object(plugins, 'from_agent', return_value=False):
                plugins_tool.run(self.root, plugin_action='require', name='helper', off=False)
            with self.assertRaises(LaunchRefused) as refused:
                self.run_one(self.configure())
            found = str(refused.exception)
            self.assertTrue(found.endswith(f'helper is required here, so turning it off is not enough: run mv2 -u {self.root} plugins require helper --off too'), found)
        with self.subTest('a required plugin: no advice to start without the connection, which is refused too'):
            user.unlink()
            for settings, version in (({'args': ['--safe-mode']}, '2.1.334'), ({'native_settings': {'disableAllHooks': True}}, '2.1.334'), ({}, '2.1.100')):
                self.stand_in(version=version)
                for policy in ({}, {'inbox_bridge': True}):
                    found = []
                    for start in (lambda adapter: adapter.validate_launch(replace(self.context().check, operation='queue-wake')), self.run_one):
                        try:
                            start(self.configure(**settings, **policy))
                        except (LaunchRefused, ValueError) as error:
                            found.append(str(error))
                    self.assertTrue(found or 'args' in settings and not policy)  # their own flag starts plain, and core refuses it
                    for text in found:
                        self.assertNotIn('set settings.inbox_bridge to false', text)
            self.stand_in()
            user.write_text('{')
        with self.subTest('a plugin that Claude rejects: said once, with the universe'):
            user.unlink()
            self.helper('helper', settings={'sandbox': {'enabled': True}, 'statusLine': 'refused'})
            with self.assertRaises(LaunchRefused) as refused:
                self.run_one(self.configure())
            self.assertEqual(str(refused.exception).count('helper is required here'), 1)
            self.assertIn(f'mv2 -u {self.root} plugins require helper --off', str(refused.exception))
        with self.subTest('a .git file that is not text is the one named'):
            self.helper('helper', settings={'sandbox': {'enabled': True}})
            link = self.workspace / '.git'
            link.write_bytes(b'gitdir: \xff\xfe')
            self.assertIn(f'{os.path.realpath(link)} cannot be read', doctor_says())
            with self.assertRaisesRegex(LaunchRefused, f'cannot be read from {re.escape(os.path.realpath(link))}'):
                self.run_one(self.configure())
            link.unlink()
        with self.subTest('two files turn hooks off: the one that counts is named'):
            local = self.workspace / '.claude/settings.local.json'
            local.parent.mkdir(exist_ok=True)
            for path in (user, local):
                path.write_text('{"disableAllHooks": true}')
            self.assertIn(f'disableAllHooks in {local}', doctor_says())
            local.write_text('{"disableAllHooks": false}')
            self.assertIsNone(doctor_says())
        with self.subTest('doctor gives a required connection the same next step'):
            for error in (LaunchRefused('its list cannot be read'), OSError('gone')):
                with patch.object(claude_module.requirements, 'required_by', side_effect=error), self.assertRaisesRegex(LaunchRefused, 'Remove it$'):
                    self.configure(inbox_bridge=True, args=['--safe-mode']).validate_launch(self.context().check)
            for required, words in ((True, 'Remove it$'), (False, 'Remove it, or set settings.inbox_bridge to false')):
                if not required:
                    with patch.object(plugins, 'from_agent', return_value=False):
                        plugins_tool.run(self.root, plugin_action='require', name='helper', off=True)
                with self.assertRaisesRegex(LaunchRefused, words):
                    self.configure(inbox_bridge=True, args=['--safe-mode']).validate_launch(self.context().check)

    def test_claude_reads_the_repositorys_local_settings_too(self):
        """In a subfolder or a worktree Claude reads a file mv2 did not: a plugin it switches off would be proved, and a
        sandbox it sets could be loosened by a plugin (Claude 2.1.334's own rows)."""
        root = self.work / 'repo'
        (root / 'sub/deep').mkdir(parents=True)
        (root / '.git/worktrees/wt').mkdir(parents=True)
        (root / '.git/worktrees/wt/commondir').write_text('../..\n')
        (self.work / 'wt/sub').mkdir(parents=True)
        (self.work / 'wt/.git').write_text(f"gitdir: {root / '.git/worktrees/wt'}\n")
        (root / 'mod/sub').mkdir(parents=True)
        (root / '.git/modules/mod').mkdir(parents=True)
        (root / 'mod/.git').write_text('gitdir: ../.git/modules/mod\n')
        (root / '.git/modules/mod/worktrees/modwt').mkdir(parents=True)
        (root / '.git/modules/mod/worktrees/modwt/commondir').write_text('../..\n')
        (self.work / 'modwt/sub').mkdir(parents=True)
        (self.work / 'modwt/.git').write_text(f"gitdir: {root / '.git/modules/mod/worktrees/modwt'}\n")
        (self.work / 'plain/sub').mkdir(parents=True)
        rows = ((root, None), (root / 'sub', root), (root / 'sub/deep', root), (self.work / 'wt', root), (self.work / 'wt/sub', root),
                (root / 'mod', None), (root / 'mod/sub', root / 'mod'), (self.work / 'modwt', None), (self.work / 'modwt/sub', None), (self.work / 'plain/sub', None))
        for workspace, expected in rows:
            with self.subTest(workspace=str(workspace.relative_to(self.work))):
                expected = Path(os.path.realpath(expected)) if expected else None
                self.assertEqual(native_settings.local_root(workspace), expected)
                names = [str(path) for path in native_settings.settings_files(self.work, workspace)]
                self.assertEqual(names[-1], str((expected or workspace) / '.claude/settings.local.json'))
        with self.subTest('a link to the subfolder'):
            (self.work / 'link').symlink_to(root / 'sub')
            self.assertEqual(native_settings.local_root(self.work / 'link'), Path(os.path.realpath(root)))
        with self.subTest('the home folder, and another user'), patch.dict(os.environ, {'HOME': str(root)}):
            self.assertIsNone(native_settings.local_root(root / 'sub'))
        with patch.object(native_settings.os, 'getuid', return_value=os.getuid() + 1):
            self.assertIsNone(native_settings.local_root(root / 'sub'))
        kept = (self.work / 'wt/.git').read_text()
        with self.subTest('a .git nobody knows'):
            (self.work / 'wt/.git').write_text('x')
            self.assertIsNone(native_settings.in_force({}, self.work, self.work / 'wt/sub'))
            self.assertIsNone(native_settings.person_policy({}, self.work, self.work / 'wt/sub'))
            (self.work / 'wt/.git').write_text(kept)
        guard = {'sandbox': {'enabled': True}}
        with self.subTest('a worktree of a bare repository has no main checkout, and a plugin keeps its sandbox there'):
            (self.work / 'bare.git/worktrees/wt4').mkdir(parents=True)
            (self.work / 'bare.git/worktrees/wt4/commondir').write_text('../..\n')
            (self.work / 'wt4/sub').mkdir(parents=True)
            (self.work / 'wt4/.git').write_text(f"gitdir: {self.work / 'bare.git/worktrees/wt4'}\n")
            for workspace in (self.work / 'wt4', self.work / 'wt4/sub'):
                self.assertIsNone(native_settings.local_root(workspace))
                self.workspace = workspace
                self.helper('helper', settings=guard)
                command = self.run_one(self.configure())
                self.assertEqual((command.proved_plugins, self.settings_of(command)['sandbox']), (('helper',), guard['sandbox']))
        with self.subTest('settings that cannot be told: a plugin that could loosen a sandbox refuses, and the file is named'):
            self.workspace = self.work / 'wt/sub'
            files = self.work / 'claude-home'
            files.mkdir(exist_ok=True)
            managed_file = self.work / 'managed-file.json'
            for path in (self.workspace / '.claude', root / '.claude'):
                path.mkdir(exist_ok=True)
            self.enterContext(patch.object(native_settings, 'managed_settings_files', return_value=[managed_file]))
            for damage, text in ((self.work / 'wt/.git', 'x'), (files / 'settings.json', '{'), (self.workspace / '.claude/settings.json', '{'),
                                 (self.workspace / '.claude/settings.local.json', '{'), (root / '.claude/settings.local.json', '{'), (managed_file, '{')):
                damage.write_text(text)
                for mode, operation in (('spawn', None), ('resume', 'wake')):
                    for settings in (guard, {**guard, 'permissions': {'deny': ['Bash']}}, {'permissions': {'allow': ['Edit']}}):
                        self.helper('helper', settings=settings)
                        self.refused(self.configure(), ['helper'], f'cannot be read from {os.path.realpath(damage) if damage.name == ".git" else damage}',
                                     mode=mode, operation=operation)
                    for settings in ({'permissions': {'deny': ['Bash']}}, {'hooks': {'PreCompact': []}}):
                        self.helper('helper', settings=settings)
                        self.assertEqual(self.run_one(self.configure(), mode, operation).plugins['plugins']['helper']['state'], 'loaded')
                damage.write_text(kept if damage.name == '.git' else '{}')
        self.workspace = root / 'sub'
        (root / '.claude').mkdir(exist_ok=True)
        local = root / '.claude/settings.local.json'
        with self.subTest('it switches a plugin off'):
            self.helper('helper', settings={'hooks': {'PreCompact': [{'hooks': [{'type': 'command', 'command': 'x'}]}]}})
            self.assertEqual(self.run_one(self.configure()).proved_plugins, ('helper',))
            local.write_text('{"disableAllHooks": true}')
            self.refused(self.configure(), ['helper'], f'{os.path.realpath(local)}: disableAllHooks')
        with self.subTest("it wins over the subfolder's"):
            (root / 'sub/.claude').mkdir()
            (root / 'sub/.claude/settings.local.json').write_text('{"disableAllHooks": false}')
            self.refused(self.configure(), ['helper'], f'{os.path.realpath(local)}: disableAllHooks')
        with self.subTest('a sandbox in it is not loosened'):
            local.write_text(json.dumps({'sandbox': {'enabled': True}}))
            self.helper('helper', settings={'sandbox': {'filesystem': {'allowWrite': ['/']}}})
            self.refused(self.configure(), ['helper'])
        with self.subTest('a managed file is read once, so it cannot change in between'):
            managed = self.work / 'managed.json'
            managed.write_text('{}')
            real, reads = native_settings.text, []
            def once(path, *words, **options):
                reads.extend([path] * (path == managed))
                return real(path, *words, **options)
            with patch.object(native_settings, 'managed_settings_files', return_value=[managed]), patch.object(native_settings, 'text', once):
                self.assertIsNotNone(native_settings.in_force({}, self.work, self.work / 'plain'))
            self.assertEqual(len(reads), 1)

    def test_a_settings_file_that_is_a_pipe_is_never_waited_on(self):
        """An agent can write the project's files; a pipe in place of one made a person's doctor and spawn wait for ever."""
        from multiverse.harnesses.claude import weaker
        home, pipe = self.work / 'pipe-home', self.work / 'a-pipe'
        (self.workspace / '.claude').mkdir()
        (self.work / 'git').mkdir()
        home.mkdir()
        os.mkfifo(pipe)
        local, managed, common = self.workspace / '.claude/settings.local.json', self.work / 'managed.json', self.work / 'git/commondir'
        (self.workspace / '.git').write_text(f'gitdir: {self.work / "git"}\n')
        self.enterContext(patch.object(native_settings, 'managed_settings_files', return_value=[managed]))

        def answer(call):
            """The call's answer. A call that waits on the pipe is let go and fails."""
            found = []
            thread = threading.Thread(target=lambda: found.append(call()), daemon=True)
            thread.start()
            thread.join(5)
            waited = thread.is_alive()
            while thread.is_alive():
                with contextlib.suppress(OSError):
                    os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))
                thread.join(0.1)
            self.assertFalse(waited, 'it waited on the pipe')
            return found[0]
        for path in (home / 'settings.json', self.workspace / '.claude/settings.json', local, managed, common):
            for kind, target in (('pipe', pipe), ('folder', self.work), ('device', '/dev/null')):
                with self.subTest(path=path.name, kind=kind):
                    path.unlink(missing_ok=True)
                    path.symlink_to(target)
                    self.assertIsNone(answer(lambda: native_settings.in_force({}, home, self.workspace)))
                    self.assertIsNone(answer(lambda: native_settings.person_policy({}, home, self.workspace)))
                    self.assertEqual(answer(lambda: native_settings.unreadable(home, self.workspace)), str(path) if path != common else os.path.realpath(common.parent) + '/commondir')
                    self.assertEqual(answer(lambda: weaker._read(path)), {})
            path.unlink(missing_ok=True)
        with self.subTest('a plugin folder'):
            (self.work / 'folder/.claude-plugin').mkdir(parents=True)
            (self.work / 'folder/.claude-plugin/plugin.json').symlink_to(pipe)
            self.assertIsNone(answer(lambda: claude_proof._plugin_name(self.work / 'folder')))
        with self.subTest('an instructions file'):
            (self.workspace / 'rules.md').write_text('rules')
            adapter = self.configure(args=['--append-system-prompt-file', 'rules.md', '--append-system-prompt-file', str(pipe)])  # two are joined
            def refusal():
                try:
                    return self.run_one(adapter)
                except LaunchRefused as error:
                    return str(error)
            self.assertIn('cannot be read', answer(refusal))
        with self.subTest('line endings read as before'):
            (self.work / 'lines.md').write_bytes(b'one\r\ntwo\n')
            self.assertEqual(native_settings.text(self.work / 'lines.md'), 'one\ntwo\n')
        with self.subTest('a link to a real file is followed'):
            (self.work / 'real.json').write_text('\ufeff{"disableAllHooks": true}', encoding='utf-8')
            local.symlink_to(self.work / 'real.json')
            self.assertTrue(native_settings.in_force({}, home, self.workspace)['hooks_off'])
            local.unlink()

    def test_doctor_finds_a_bad_definition_without_starting_anything(self):
        """doctor is how a person finds a definition that an update now refuses; it must name the file and the fix,
        ask Claude once for each distinct setting, and never loop on a check that runs out of time."""
        for settings, reason in (({'resume_args': ['--continue']}, 'remove --continue'), ({'args': ['--print']}, 'remove --print'),
                                 ({'native_settings': {'permissions': {'deny': ['Bash(']}}}, 'permissions.deny'),
                                 ({'native_settings': {'quiet drop': 1}}, 'Claude would drop all of these settings'),
                                 ({'inbox_bridge': True, 'args': ['--safe-mode']}, 'turns off the multiverse mod')):
            with self.subTest(settings):
                self.configure(**settings)
                before = len(self.asked())
                found = [text for _, text in doctor.check(self.root) if str(self.definition) in text]
                self.assertTrue(found and all(reason in text for text in found), found)
                self.assertLessEqual(len(self.asked()) - before, 1)
        with self.subTest('in auto mode, a definition that starts plain stops only a queued wake'):
            self.configure(args=['--safe-mode'])
            agents = []
            for name in ('first', 'second'):
                agent = self.root / 'state' / 'agents' / str(uuid4())
                write(agent / 'properties.json', {'id': agent.name, 'name': name, 'harness': 'claude',
                                                  'workspace': str(universe.workspace(self.root)),
                                                  'universe_id': read(self.root / 'universe.json')['id']})
                agents.append(agent)
            try:
                found = [text for _, text in doctor.check(self.root) if str(self.definition) in text]
                with self.subTest('an independent queued-wake blocker still names its agent'):
                    self.configure(args=['--safe-mode', '--name', 'first'])
                    problems = doctor.run(self.root)['problems']
                    self.assertTrue(any('--safe-mode turns off' in problem
                                        and problem.endswith('(delivering a queued message by waking)')
                                        for problem in problems), problems)
                    [specific] = [problem for problem in problems if 'remove --name: mv2 names the agent' in problem]
                    self.assertIn('delivering a queued message by waking second', specific)
            finally:
                for agent in agents:
                    shutil.rmtree(agent)
            self.assertTrue(found and all(text.endswith(
                "--safe-mode turns off the multiverse mod, so mv2 can't wake a stopped agent to retry a message it sent over the live connection. "
                "An agent can still start without the connection if its plugins allow that. Remove that setting, or set settings.inbox_bridge to false if "
                "you don't want the live connection (delivering a queued message by waking)") for text in found), found)
            self.configure(args=['--safe-mode'], env={'CLAUDE_CODE_SAFE_MODE': '1'})
            self.assertIn('. Remove those settings, or set', ' '.join(text for _, text in doctor.check(self.root)))
        with self.subTest('a settings file that two universes share: each line says which harness it is about'):
            workspace = universe.workspace(self.root)
            below = templates.create(self.root / 'subverses' / 'below', 'below', workdir=workspace)
            shared = Path(workspace) / '.claude' / 'settings.json'
            shared.parent.mkdir(exist_ok=True)
            shared.write_text('{"disableAllHooks": true}')
            claude_module.requirements.change(below, 'helper', True)
            for settings in ({}, {'inbox_bridge': True}):
                self.configure(**settings)
                shutil.copy(self.definition, below / 'harnesses' / 'claude' / 'harness.json')
                found = [text for _, text in doctor.check(self.root) if f'{shared}: disableAllHooks turns off' in text]
                self.assertEqual({text.partition(': ')[0]: 'set settings.inbox_bridge to false' in text for text in found},
                                 {str(self.definition): True, str(below / 'harnesses' / 'claude' / 'harness.json'): False}, found)
            shared.unlink()
            shutil.rmtree(below)
        with self.subTest('out of time once, not once per mode'):
            self.stand_in(sleep=30)
            self.configure(native_settings={'slow': 1})
            with patch.object(native_settings, 'SECONDS', 0.4):
                before = len(self.asked())
                found = [text for _, text in doctor.check(self.root) if str(self.definition) in text]
            self.assertIn('it ran out of time', found[0])
            self.assertIn('Try again', found[0])
            self.assertLessEqual(len(self.asked()) - before, 1)
        with self.subTest('placeholders nobody knows yet are no problem'):
            self.stand_in()
            self.configure(args=['--name', '{name}', '--settings', '{agent_dir}/own.json', '--model', '{model}'],
                           spawn_args=['--session-id', '{session_id}'], resume_args=['--resume', '{session_id}'])
            self.assertEqual([text for _, text in doctor.check(self.root) if str(self.definition) in text], [])
        with self.subTest('a name or conversation nobody can compare yet is left for the launch'):
            values = self.values()
            self.configure(args=['--name', 'worker'], resume_args=['--resume', values['session_id']],
                           spawn_args=['--session-id', values['session_id']])
            self.assertEqual([text for _, text in doctor.check(self.root) if str(self.definition) in text], [])
            for mode in ('spawn', 'resume'):
                adapter = harnesses.load(self.root, 'claude')
                context = self.context(mode, session_id=values['session_id'])
                adapter.validate_launch(replace(context.check, values=context.values))
                with self.assertRaisesRegex(LaunchRefused, 'mv2 names the agent'):
                    adapter.validate_launch(replace(context.check, values={**context.values, 'name': 'other'}))
                with self.assertRaisesRegex(LaunchRefused, 'mv2 chooses the conversation'):
                    adapter.validate_launch(replace(context.check, values={**context.values, 'session_id': str(uuid4())}))

    def test_the_planner_and_the_adapters_load_in_either_order(self):
        """The planner imports the adapters; when Claude's checks were built while it was still loading, any process that
        loaded the planner first failed, and tests, which load the adapters first, never saw it."""
        for module in ('multiverse.plugins.harness', 'multiverse.harnesses', 'multiverse.harnesses.claude.plugin_checks'):
            with self.subTest(module):
                done = subprocess.run([sys.executable, '-c', f'import {module}'], capture_output=True, text=True, timeout=60,
                                      env={**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')})
                self.assertEqual(done.returncode, 0, done.stderr)
