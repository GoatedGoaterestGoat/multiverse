"""What a Claude launch keeps of mv2's, the person's and plugins' flags and settings, with a stand-in for Claude."""
import contextlib
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from multiverse import harnesses, plugins
from multiverse.harnesses.claude import FUNCTION_HOOKS, IDENTITY, MOD, launch, native_settings
from multiverse.harnesses.claude import proof as claude_proof
from multiverse.harnesses.types import LaunchArguments, LaunchCheck, LaunchContext, LaunchRefused, SessionHandle
from multiverse.plugins import api, loader
from multiverse.plugins import harness as plugin_harness
from multiverse.plugins.harness import LaunchPlan, Offer
from multiverse.runtime import lifecycle
from multiverse.store import read, write
from multiverse.tools import doctor
from multiverse.tools import plugins as plugins_tool
from test_plugins import PluginTestCase

FIXTURE = Path(__file__).parent / 'fixtures/claude/secondbrain-settings.json'

# Loads --settings the way Claude 2.1.334 answers an initialize request: it drops all of them for a bad mode, skips a
# bad hooks value, and refuses to start with a bad sandbox. It writes down each call.
CLAUDE = '''#!{python}
import json, os, sys, time
words = sys.argv[1:]
if '--version' in words:
    print('{version} (Claude Code)'); sys.exit()
def value(flag): return words[words.index(flag) + 1]
settings = json.loads(value('--settings'))
with open({calls!r}, 'a') as calls:
    calls.write(json.dumps({{'words': words, 'settings': settings, 'env': dict(os.environ), 'cwd': os.getcwd()}}) + '\\n')
time.sleep({sleep})
if {unknown}: print('error: unknown option --safe-mode', file=sys.stderr); sys.exit(1)
if {broken} or settings.get('statusLine', {{}}).get('crash') or "'crash'" in str(settings.get('hooks')): sys.exit(126)
if settings.get('hooks') and settings.get('statusLine', {{}}).get('crash beside hooks'): sys.exit(126)
once = settings.get('statusLine', {{}}).get('crash once')
if once and not os.path.exists(once): open(once, 'w').close(); sys.exit(126)
style, log = settings['outputStyle'], ''
skipped = 'now [ERROR] Invalid setting skipped without dialog (automated session): --settings (inline JSON): '
if settings.get('permissions', {{}}).get('defaultMode', 'plan') not in ('plan', 'acceptEdits', 'bypassPermissions'):
    style, log = 'default', skipped + 'permissions.defaultMode: Invalid value "zzz"'
if settings.get('quiet drop'): style = 'default'
if settings.get('both a') and (settings.get('both b') or settings.get('statusLine', {{}}).get('both b')): style = 'default'
if settings.get('hooks') and settings.get('statusLine', {{}}).get('no hooks'): style = 'default'
if settings.get('statusLine', {{}}).get('refused') or 'refused' in str(settings.get('hooks')): style = 'default'
if settings.get('part'): log = skipped + 'part: This field was ignored.'
open(value('--debug-file'), 'w').write(log)
if settings.get('sandbox', {{}}).get('enabled') == 'yes':
    print('Error: sandbox required', file=sys.stderr); sys.exit(1)
print(json.dumps({{'type': 'control_response', 'response': {{'response': {{
    **({{}} if {silent} else {{'output_style': style}}), 'sandbox_enabled': settings.get('sandbox', {{}}).get('enabled') is True and not settings.get('no sandbox')}}}}}}))
'''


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
        self.claude.write_text(CLAUDE.format(python=sys.executable, version=version, calls=str(self.calls), sleep=sleep,
                                             broken=broken, silent=silent, unknown=unknown))
        self.claude.chmod(0o755)
        from multiverse.harnesses import claude as module
        module._versions.clear()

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

    def test_a_check_that_cannot_finish_keeps_a_plugin_and_refuses_where_limits_could_be_lost(self):
        """A busy machine, or a script that needs the person's home, can stop the check though Claude runs. Dropping
        plugins there loses compaction's guard, and going on beside a sandbox could lose that; both look like a normal
        start."""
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
                        self.assertEqual(self.run_one(adapter).plugins['problems'], notes[:1])
                    with patch('multiverse.plugins.loader.active', side_effect=OSError('broken')):
                        self.assertEqual(self.run_one(adapter).plugins['problems'], notes[:1])
                with self.subTest('one note for plugins with one reason', check=label):
                    self.helper('other', settings=hook('Stop'))
                    self.assertEqual(self.run_one(self.configure()).plugins['problems'],
                                     [f'the Claude settings of plugins helper, other were not checked: {why}'])
                    self.enable('other', False)
        with self.subTest('too old to check: such a Claude takes no plugin settings, so only the person has some'):
            self.stand_in(version='2.1.100')
            self.assertIn('it is too old', self.run_one(self.configure(native_settings={'outputStyle': 'Explanatory'})).plugins['problems'][0])
            with self.assertRaisesRegex(LaunchRefused, 'it is too old: update it to 2.1.169 or newer.* sets sandbox'):
                self.run_one(self.configure(native_settings={'sandbox': {'enabled': True}}))
            self.stand_in()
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
        with self.subTest('a crash with one plugin, twice, and none without it: that plugin is left out'):
            for native in ({}, {'sandbox': {'enabled': True}}):
                self.helper('helper', settings={'statusLine': {'crash': True}})
                self.helper('other', settings=hook('PreCompact'))
                command = self.run_one(self.configure(**({'native_settings': native} if native else {})))
                self.assertEqual([command.plugins['plugins'][name]['state'] for name in ('helper', 'other')], ['skipped', 'loaded'])
                self.assertEqual(command.plugins['problems'], ['plugin helper was left out: Claude fails with its settings (it exited with 126 '
                                                               'in an empty home folder) and works without them'])
                self.enable('other', False)
        with self.subTest('one crash is tried again'):
            self.helper('helper', settings={'statusLine': {'crash once': str(self.work / 'crashed')}})
            command = self.run_one(self.configure())
            tries = [call for call in self.asked() if 'crash once' in call['settings'].get('statusLine', {})]
            self.assertEqual((command.plugins['plugins']['helper']['state'], len(tries)), ('loaded', 2))
            self.assertNotIn('problems', command.plugins)
        with self.subTest('a crash only together, and none alone, points to no plugin'):
            together, alone = hook('PreCompact'), {'statusLine': {'crash beside hooks': True}}
            for first, second in ((together, alone), (alone, together)):
                self.helper('helper', settings=first)
                self.helper('other', settings=second)
                command = self.run_one(self.configure())
                self.assertEqual([command.plugins['plugins'][name]['state'] for name in ('helper', 'other')], ['loaded', 'loaded'])
                self.assertEqual(command.plugins['problems'], [f'the Claude settings of plugins helper, other were not checked: {home}'])
                with self.assertRaisesRegex(LaunchRefused, 'native_settings sets sandbox'):
                    self.run_one(self.configure(native_settings={'sandbox': {'enabled': True}}))
            with self.subTest('beside one that crashes alone'):
                self.helper('bad', settings={'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'crash'}]}]}})
                self.helper('helper', settings={'statusLine': {'type': 'command', 'command': 'x'}})
                self.enable('other', False)
                states = self.run_one(self.configure()).plugins['plugins']
                self.assertEqual([states[name]['state'] for name in ('bad', 'helper')], ['skipped', 'loaded'])
                self.enable('bad', False)
        with self.subTest('a plugin that crashed twice alone gets no third try, and only it is left out'):
            pair = [Offer('a', claude_settings=hook('PreCompact')), Offer('b', claude_settings={'statusLine': {'x': 1}})]
            tries = []
            def prove(settings, again=False):
                a, b = 'hooks' in settings, 'statusLine' in settings
                if a and not b:
                    tries.append(1)
                return crash if a and (b or len(tries) < 3) else None
            plan = LaunchPlan()
            plan.plugins.update({offer.name: {'state': 'loaded'} for offer in pair})
            kept = plugin_harness._validated(pair, plan, self.checks(prove))
            self.assertEqual(([offer.name for offer in kept], len(tries)), (['b'], 2))
            self.assertIn('works without them', plan.plugins['a']['reason'])
        with self.subTest('time that runs out after each was asked alone costs no good plugin'):
            for limit in range(1, 9):  # together twice, a twice, without it, b: the sixth is the last one needed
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
                self.assertEqual(kept, ['b'] if limit >= 5 else ['a', 'b'], limit)
                self.assertEqual(bool(checks.problems), limit < 6, limit)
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
                        self.assertEqual(self.run_one(adapter).plugins['plugins']['helper']['state'], 'skipped')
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
            with self.assertRaisesRegex(LaunchRefused, 'plugin helper sets sandbox'):
                self.run_one(self.configure())
        with self.subTest('works without it only if Claude says so'):
            checks = self.checks(lambda settings, again=False: crash if 'hooks' in settings else 'Claude does not take x')
            self.assertIsNone(checks.validate([Offer('a', claude_settings=hook('PreCompact'))]))
            self.assertEqual(list(checks.unchecked), ['a'])
        with self.subTest('Claude answers, so only that plugin is left out'):
            for native in ({}, {'sandbox': {'enabled': True}}):
                self.helper('helper', settings={'statusLine': {'refused': True}})
                self.helper('other', settings=hook('PreCompact'))
                command = self.run_one(self.configure(**({'native_settings': native} if native else {})))
                self.assertEqual([command.plugins['plugins'][name]['state'] for name in ('helper', 'other')], ['skipped', 'loaded'])
                self.assertEqual(len(command.plugins['problems']), 1)
                self.enable('other', False)
        offers = [Offer('a-limits', claude_settings={'sandbox': {'enabled': True}}), Offer('b-plain', claude_settings=hook('PreCompact'))]
        for label, together, limits, plain in (('the other runs out of time', no, None, timeout),
                                               ('only together a crash', crash, None, None), ('the limits crash', crash, crash, None)):
            def prove(settings, again=False):
                found = {(True, True): together, (True, False): limits, (False, True): plain}.get(('sandbox' in settings, 'hooks' in settings))
                return found() if callable(found) else found
            with self.subTest("another plugin's limits are never dropped: " + label):
                plan = LaunchPlan()
                plan.plugins.update({offer.name: {'state': 'loaded'} for offer in offers})
                with self.assertRaisesRegex(plugin_harness.Unproved, 'plugin a-limits sets sandbox'):
                    plugin_harness._validated(offers, plan, self.checks(prove))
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
                with self.assertRaisesRegex(LaunchRefused, 'plugin helper sets sandbox'):
                    self.run_one(self.configure())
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
        with self.subTest('no note about a plugin that is left out'):
            checks.unchecked['a'] = late
            checks.leaving_out({'a': 'no'})
            self.assertEqual(checks.problems, [])
        with self.subTest('only a finished pass is remembered, and then nothing is said'):
            self.stand_in()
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

    def test_claudes_refusal_never_takes_a_plugins_limits_away(self):
        """A plugin Claude refuses is left out; one that sets a sandbox would take it along, and the agent would start
        without limits a person relies on, with only a note."""
        hook = {'hooks': {'PreCompact': [{'hooks': [{'type': 'command', 'command': 'guard'}]}]}}
        box, no = {'sandbox': {'enabled': True}}, {'quiet drop': True}
        looks = {'statusLine': {'refused': True}}
        rows = {  # plugins' settings -> the plugin whose limits would be lost, or the plugins that stay
            'its own limits': ({'one': {**box, **no}}, 'one'), 'a key nobody knows is a limit': ({'one': no}, 'one'),
            'its own limits, beside a good one': ({'one': {**box, **no}, 'two': hook}, 'one'),
            'together, one with limits': ({'one': {**box, 'both a': 1}, 'two': {'statusLine': {'both b': 1}}}, 'one'),
            'no limits': ({'one': looks}, ()), 'no limits, beside a good one': ({'one': looks, 'two': hook}, ('two',)),
            'no limits, beside limits that are fine': ({'one': looks, 'two': box}, ('two',)),
            'together, no limits': ({'one': {'statusLine': {'no hooks': 1}}, 'two': hook}, ()),
            'the rest together, one with limits': ({'one': looks, 'three': {**box, 'both a': 1}, 'two': {'statusLine': {'both b': 1}}}, 'three'),
        }
        for label, (offers, expected) in rows.items():
            for mode, operation in (('spawn', None), ('resume', 'wake')):
                with self.subTest(label, operation=operation):
                    for name in ('one', 'two', 'three'):
                        if name in offers:
                            self.helper(name, settings=offers[name])
                        else:
                            self.enable(name, False)
                    if isinstance(expected, str):
                        with self.assertRaises(LaunchRefused) as refused:
                            self.run_one(self.configure(), mode, operation)
                        for word in (f'plugin {expected} sets ', 'mv2 plugins disable', *(() if 'good' in label or 'rest' in label else offers)):
                            self.assertIn(word, str(refused.exception))
                    else:
                        found = self.run_one(self.configure(), mode, operation).plugins['plugins']
                        self.assertEqual(tuple(name for name in sorted(offers) if found[name]['state'] == 'loaded'), expected)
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

    def test_a_plugin_never_loosens_the_persons_sandbox_or_the_connection(self):
        """A plugin could open a socket, allow a tool, or turn the mod off through Claude settings; the person would
        see a running agent and no sandbox they set. Their own settings files count as well as the definition."""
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
            'commands outside it': {'sandbox': {'allowUnsandboxedCommands': True}},
            'writes': {'sandbox': {'filesystem': {'allowWrite': ['/']}}}, 'a key nobody knows': {'sandbox': {'newKey': True}},
            'an allow rule': {'permissions': {'allow': ['Edit(//**)']}}, 'a folder': {'permissions': {'additionalDirectories': ['/']}},
            'a mode': {'permissions': {'defaultMode': 'plan'}},
            'a denial taken back': {'sandbox': {'filesystem': {'denyWrite': ['!/state']}}},
            'a rule taken back': {'permissions': {'deny': ['Read(!//state/**)']}},
        }
        tightening = {
            'more denied': {'sandbox': {'filesystem': {'denyWrite': ['/more'], 'denyRead': ['/key']}}},
            'no way out': {'sandbox': {'allowUnsandboxedCommands': False}}, 'the same': {'sandbox': sandbox},
            'deny and ask': {'permissions': {'deny': ['Bash'], 'ask': ['Edit']}},
        }
        for source, make in sources.items():
            settings, path = make()
            if path is not None:
                path.parent.mkdir(exist_ok=True)
                path.write_text(json.dumps({'sandbox': sandbox}))
            for label, offer in (*loosening.items(), *tightening.items()):
                with self.subTest(source=source, offer=label):
                    self.helper('helper', settings=offer, environment={'HELPER': '1'})
                    command = self.run_one(self.configure(**settings))
                    record = command.plugins['plugins']['helper']
                    if label in tightening:
                        self.assertEqual(record.get('added'), ['claude_settings', 'environment'], record)
                    else:
                        self.assertEqual(record['state'], 'skipped')
                        self.assertNotIn('HELPER', command.environment)
                        self.assertIn('plugin helper was left out', command.plugins['problems'][0])
                    if path is None:
                        found = self.settings_of(command)['sandbox']
                        self.assertEqual((found['enabled'], found['network']), (True, sandbox['network']))
            if path is not None:
                path.unlink()
        with self.subTest("an administrator's sandbox counts, whatever the definition says"):
            managed = self.work / 'managed.json'
            managed.write_text(json.dumps({'sandbox': sandbox}))
            with patch.object(native_settings, 'managed_settings_files', return_value=[managed]):
                for native in ({}, {'sandbox': {'enabled': False}}):
                    self.helper('helper', settings=loosening['writes'])
                    command = self.run_one(self.configure(native_settings=native))
                    self.assertEqual(command.plugins['plugins']['helper']['state'], 'skipped', native)
        with self.subTest('a rule that takes another back stays out without a sandbox too'):
            self.helper('helper', settings=loosening['a rule taken back'])
            self.assertEqual(self.run_one(self.configure()).plugins['plugins']['helper']['state'], 'skipped')
        with self.subTest('a settings file that cannot be read: only what can loosen a sandbox stays out'):
            (home / 'settings.json').write_text('{')
            self.helper('helper', settings=loosening['a socket'])
            with self.assertRaisesRegex(LaunchRefused, 'plugin helper sets sandbox, and the agent would start without it'):
                self.run_one(self.configure())
            for label, offer, state in (('an allow rule', loosening['an allow rule'], 'skipped'), ('a hook', {'hooks': {'Stop': []}}, 'loaded'),
                                        ('deny', tightening['deny and ask'], 'loaded')):
                self.helper('helper', settings=offer)
                self.assertEqual(self.run_one(self.configure()).plugins['plugins']['helper']['state'], state, label)
            (home / 'settings.json').unlink()
        with self.subTest('without a sandbox of theirs, a plugin may bring its own'):
            self.helper('helper', settings={'sandbox': sandbox, 'permissions': {'allow': ['Read(//x)']}})
            self.assertEqual(self.settings_of(self.run_one(self.configure()))['sandbox'], sandbox)
        with self.subTest('two plugins: what is denied adds up'):
            self.helper('other', settings={'sandbox': {'filesystem': {'denyWrite': ['/else']}}})
            self.assertEqual(self.settings_of(self.run_one(self.configure()))['sandbox']['filesystem'], {'denyWrite': ['/state', '/else']})
            self.enable('other', False)
        with self.subTest("one plugin never opens another's sandbox: refused, naming both; the rest starts beside it"):
            box = {**sandbox, 'allowUnsandboxedCommands': False}
            opening = {**{label: offer for label, offer in loosening.items() if label not in ('a mode', 'an allow rule', 'a rule taken back')},
                       'an edit rule': {'permissions': {'allow': ['Edit(//etc/**)']}},
                       'a site': {'permissions': {'allow': ['WebFetch(domain:x.y)']}},
                       'a mode, where leaving is allowed': {'permissions': {'defaultMode': 'bypassPermissions'}}}
            harmless = {'a hook': {'hooks': {'PreCompact': [{'hooks': [{'type': 'command', 'command': 'guard'}]}]}},
                        'its own tool': {'permissions': {'allow': ['mcp__x__y', 'Read(//key)', 'Edit', 'Bash(ls:*)']}},
                        'accept edits': {'permissions': {'defaultMode': 'acceptEdits'}},
                        'leaving stays forbidden': {'permissions': {'defaultMode': 'bypassPermissions'}},
                        'the same': {'sandbox': box}, 'part of it': {'sandbox': {'network': sandbox['network']}},
                        **{label: offer for label, offer in tightening.items() if label != 'the same'}}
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
                                self.assertIn(f'mv2 plugins disable {name}', str(refused.exception))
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
                for model, state in (('sonnet', 'skipped'), (None, 'loaded')):
                    self.assertEqual(self.run_one(self.configure(), model=model).plugins['plugins']['two']['state'], state)
            self.helper('two', environment={'CLAUDE_CODE_USE_BEDROCK': '1'})
            found = self.run_one(self.configure(env={'CLAUDE_CODE_USE_BEDROCK': '1'}), model='sonnet').plugins['plugins']['two']
            self.assertEqual(found['state'], 'loaded')
            self.enable('two', False)
        with self.subTest('never the connection'):
            for offer in ({'disableAllHooks': True}, {'enabledPlugins': {'multiverse@inline': False}},
                          {'crossSessionInbound': 'hold'}, {'env': {'CLAUDE_CODE_SAFE_MODE': '1'}}, {'permissions': {'deny': ['Bash(']}}):
                self.helper('helper', settings=offer)
                command = self.run_one(self.configure())
                self.assertEqual((command.plugins['plugins']['helper']['state'], command.native_mode['mode']), ('skipped', 'bridge'), offer)
            self.helper('helper', environment={'CLAUDE_CODE_SIMPLE': '1'})
            self.assertEqual(self.run_one(self.configure()).plugins['plugins']['helper']['state'], 'skipped')
        with self.subTest('one bad plugin costs only itself; two bad only together are both left out'):
            self.helper('helper', settings={'hooks': {'PreCompact': [{'hooks': [{'type': 'command', 'command': 'x'}]}]}})
            self.helper('other', settings={'statusLine': {'no hooks': 1}})
            self.helper('bad', settings={'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'refused'}]}]}})
            command = self.run_one(self.configure())
            states = {name: command.plugins['plugins'][name]['state'] for name in ('bad', 'helper', 'other')}
            self.assertEqual(states, dict.fromkeys(states, 'skipped'))
            self.enable('other', False)
            loader.reset()
            command = self.run_one(self.configure())
            self.assertEqual([command.plugins['plugins'][name]['state'] for name in ('bad', 'helper')], ['skipped', 'loaded'])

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
                self.assertEqual(self.run_one(self.configure(**settings)).proved_plugins, ())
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
        for label, change in (('a problem of its own', {'problem': 'cannot work'}),
                              ('one of its folders does not fit', {'claude': ({'dir': 'claude'}, {'dir': 'newer', 'min_version': '9.0.0'})}),
                              ('it adds nothing', {'claude': (), 'environment': {}, 'claude_settings': {}}),
                              ('left out', {'claude_settings': {'disableAllHooks': True}})):
            with self.subTest(label):
                plugin('guard', **change)
                self.assertEqual(self.run_one(self.configure()).proved_plugins, ())
        with self.subTest('another plugin takes its name in Claude, which runs the first'):
            plugin('guard')
            plugin('also', native='guard', environment={}, claude_settings={})
            self.assertEqual(self.run_one(self.configure()).proved_plugins, ('also',))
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
                self.assertEqual(self.run_one(self.configure()).proved_plugins, ())
            with self.subTest('a plugin without hooks or folder stays proved'):
                plugin('guard', claude=(), claude_settings={'permissions': {'deny': ['Bash']}})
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
        with self.subTest('its folder is gone'):
            Path(argv[folder + 1], '.claude-plugin/plugin.json').unlink()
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
            self.assertIn(str(user), self.run_one(self.configure()).plugin_proof_problems['helper'])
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
            with self.assertRaisesRegex(LaunchRefused, 'Remove it, or set settings.inbox_bridge to false'):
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
        with self.subTest('settings that cannot be told: a plugin with limits is never left out'):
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
                    for settings, key in ((guard, 'sandbox'), ({**guard, 'permissions': {'deny': ['Bash']}}, None)):
                        self.helper('helper', settings=settings)
                        with self.assertRaises(LaunchRefused) as refused:
                            self.run_one(self.configure(), mode, operation)
                        for word in ('plugin helper sets ', f'cannot be read from {os.path.realpath(damage) if damage.name == ".git" else damage}', 'mv2 plugins disable'):
                            self.assertIn(word, str(refused.exception))
                    for settings, state in (({'permissions': {'allow': ['Edit']}}, 'skipped'), ({'permissions': {'deny': ['Bash']}}, 'loaded'),
                                            ({'hooks': {'PreCompact': []}}, 'loaded')):
                        self.helper('helper', settings=settings)
                        self.assertEqual(self.run_one(self.configure(), mode, operation).plugins['plugins']['helper']['state'], state)
                damage.write_text(kept if damage.name == '.git' else '{}')
        self.workspace = root / 'sub'
        (root / '.claude').mkdir(exist_ok=True)
        local = root / '.claude/settings.local.json'
        with self.subTest('it switches a plugin off'):
            self.helper('helper', settings={'hooks': {'PreCompact': [{'hooks': [{'type': 'command', 'command': 'x'}]}]}})
            self.assertEqual(self.run_one(self.configure()).proved_plugins, ('helper',))
            local.write_text('{"disableAllHooks": true}')
            self.assertEqual(self.run_one(self.configure()).proved_plugins, ())
        with self.subTest("it wins over the subfolder's"):
            (root / 'sub/.claude').mkdir()
            (root / 'sub/.claude/settings.local.json').write_text('{"disableAllHooks": false}')
            self.assertEqual(self.run_one(self.configure()).proved_plugins, ())
        with self.subTest('a sandbox in it is not loosened'):
            local.write_text(json.dumps({'sandbox': {'enabled': True}}))
            self.helper('helper', settings={'sandbox': {'filesystem': {'allowWrite': ['/']}}})
            self.assertEqual(self.run_one(self.configure()).plugins['plugins']['helper']['state'], 'skipped')
        with self.subTest('a managed file is read once, so it cannot change in between'):
            managed = self.work / 'managed.json'
            managed.write_text('{}')
            real, reads = Path.read_text, []
            def once(path, *words, **options):
                reads.extend([path] * (path == managed))
                return real(path, *words, **options)
            with patch.object(native_settings, 'managed_settings_files', return_value=[managed]), patch.object(Path, 'read_text', once):
                self.assertIsNotNone(native_settings.in_force({}, self.work, self.work / 'plain'))
            self.assertEqual(len(reads), 1)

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
            found = [text for _, text in doctor.check(self.root) if str(self.definition) in text]
            self.assertTrue(found and all('queued wake' in text for text in found), found)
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
