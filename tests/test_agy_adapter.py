"""Antigravity CLI adapter, local bridge, hooks/statusLine and real tmux handoff contracts."""
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from multiverse import harnesses
from multiverse.harnesses import agy
from multiverse.harnesses.agy import AgyAdapter, BRIDGE
from multiverse.harnesses.agy import bridge as agy_bridge
from multiverse.harnesses.agy import storage as agy_storage
from multiverse.harnesses.base import PARENT_AGY
from multiverse.harnesses.types import (Capability, CommandSpec, LaunchContext, LaunchRefused, Message, NativeEndpoint,
                                        RestartRequired, SessionHandle, ShellCallbackResult)
from multiverse.runtime import agent_policy, launch_files, lifecycle, native, runner
from multiverse.store import now, read, write
from multiverse.tools import _messaging
from multiverse.universe import agents
from native_cli import forbidden_python, mv2_launcher
from test_multiverse import BaseTest, TerminalBase, until


_POST_STEP = [1000]


def user_message(text):
    """The `PreInvocation` reply that delivers `text` as a real user message before the model call."""
    return {'injectSteps': [{'userMessage': text}]}


def inject(text):
    """The `PostInvocation` reply that delivers `text` as a real user message and keeps the loop going."""
    return {'injectSteps': [{'userMessage': text}], 'terminationBehavior': 'force_continue'}


def post_invocation(agent_dir, conv_id, env, *, tool_calls=False, status='DONE', expected_launch_id=None, **payload):
    """Append a finished model step to the recorded transcript, then fire `PostInvocation` as agy does."""
    props = read(Path(agent_dir) / 'properties.json')
    log = Path(props['native_session_home']) / 'brain' / conv_id / '.system_generated' / 'logs' / 'transcript.jsonl'
    log.parent.mkdir(parents=True, exist_ok=True)
    _POST_STEP[0] += 1
    row = {'step_index': _POST_STEP[0], 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': status,
           'created_at': now(), 'content': 'done'}
    if tool_calls:
        row['tool_calls'] = [{'name': 'run_command', 'args': {}}]
    with log.open('a') as handle:
        handle.write(json.dumps(row) + '\n')
    return agy_bridge.handle_hook('PostInvocation', {'conversationId': conv_id, **payload}, env=env,
                                  expected_launch_id=expected_launch_id)


class _LoopbackListener:
    """Minimal loopback TCP listener for endpoint pinning tests (no HTTP or ConversationService endpoints)."""

    def __init__(self):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(('127.0.0.1', 0))
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self.address = f'127.0.0.1:{self.port}'
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=5)


class AgyAdapterUnitTest(BaseTest):
    def _values(self, **overrides):
        launch_dir = self.work / 'agent' / 'launches' / str(uuid4())
        values = {
            'name': 'builder',
            'agent_id': str(uuid4()),
            'session_id': str(uuid4()),
            'bootstrap': 'Universe bootstrap instructions.',
            'bootstrap_json': '"Universe bootstrap instructions."',
            'task': '--help\n$(false)',
            'agent_dir': str(self.work / 'agent'),
            'harness_dir': str(self.root / 'harnesses' / 'agy'),
            'launch_dir': str(launch_dir),
            'session_file': str(self.work / 'agent' / 'session.jsonl'),
            'bootstrap_file': str(launch_dir / 'bootstrap.md'),
            'task_file': str(launch_dir / 'task.md'),
            'workspace': str(self.work),
            'model': 'gemini-3.8-flash-low',
            'control_socket': str(self.work / 'rpc.sock'),
        }
        values.update(overrides)
        return values

    def _create_saved_conversation(self, native_id, *, brain_only=False):
        home = agy_storage.agy_home()
        if brain_only:
            _, transcript = agy_storage.transcript_paths(native_id, home)
            transcript.parent.mkdir(parents=True, exist_ok=True)
            transcript.write_text(json.dumps({'type': 'USER_INPUT', 'content': 'hello'}) + '\n')
        else:
            from multiverse.harnesses.agy import db as agy_db
            db = home / 'conversations' / f'{native_id}.db'
            db.parent.mkdir(parents=True, exist_ok=True)
            db.write_bytes(agy_db.write_database(agy_db.TrajectoryMeta(native_id, native_id), ()))
        return home

    def _trust_workspace(self, workspace=None):
        home = agy_storage.agy_home()
        settings = home / 'settings.json'
        settings.parent.mkdir(parents=True, exist_ok=True)
        existing = json.loads(settings.read_text()) if settings.exists() else {}
        trusted = list(existing.get('trustedWorkspaces') or [])
        target = os.path.realpath(workspace or self.work)
        if target not in trusted:
            trusted.append(target)
        existing['trustedWorkspaces'] = trusted
        settings.write_text(json.dumps(existing) + '\n')
        return settings

    def test_spawn_resume_settings_merge_and_missing_conversation_refusal(self):
        """Agy spawn/resume place --prompt-interactive last, write AGENTS.md/hooks/settings launch_files, merge user
        --settings instead of clobbering it, scrub PARENT_AGY, and refuse resume when no saved conversation exists;
        fragile because agy --conversation <missing> silently starts a fresh session and last --settings wins."""
        user_settings = self.work / 'user-agy-settings.json'
        user_settings.write_text(json.dumps({'theme': 'ocean', 'sandbox': {'enabled': True}}))
        adapter = AgyAdapter.configured('agy', {'args': ['--settings', str(user_settings)]})
        repo_ws = self.work / 'repo-workspace'
        repo_ws.mkdir()
        values = self._values(workspace=str(repo_ws))

        with self.subTest('bridged spawn merges user settings, adds minimal sandbox allow rules and keeps prompt last'):
            user_settings.write_text(json.dumps({
                'theme': 'ocean',
                'sandbox': {'enabled': True},
                'permissions': {
                    'allow': [
                        'read_file(/custom)',
                        'read_file(~/.aws)',
                        'read_file(~//.aws)',
                        'write_file(~/scratch/out/)',
                        'command(cat ~/.aws/config)',
                        'read_file(~/Library/Application Support/custom-app)',
                        'read_file(~/.gemini/GEMINI.md)',
                        'read_file(~/.gemini/config/mcp_config.json)',
                        'read_file(~/.gemini/antigravity-cli/brain/session-1)',
                        'read_file(~/.ssh)',
                        'read_file(~//.ssh)',
                        'read_file(~/.gnupg)',
                        'read_file(~/.gemini/antigravity-browser-profile)',
                        'read_file(~/.gemini/antigravity-browser-profile/Default/Cookies)',
                        'read_file(~/.gemini/jetski-standalone-oauth-token)',
                        'read_file(~/.gemini/antigravity-cli/antigravity-oauth-token)',
                        'read_file(~/.gemini/antigravity-cli/jetski-oauth-token)',
                        'read_file(~/.gemini/antigravity-cli/jetski-cli-oauth-token)',
                        'read_file(~/.gemini/antigravity/antigravity-oauth-token)',
                        'read_file(~/.gemini/antigravity-cli/mcp_oauth_tokens.json)',
                        'read_file(~/.gemini/antigravity-cli/cache/acp-auth-state.json)',
                        'read_file(~/Library/Application Support/antigravity/plugin-secrets.json)',
                        'read_file(~/.config/antigravity/plugin-secrets.json)',
                        'read_file(~/Library/Application Support/antigravity/byok-secrets.json)',
                        'read_file(~/.config/antigravity/byok-secrets.json)',
                        'read_file(~/.gemini/antigravity-cli)',
                        'read_file(~/Library/Keychains)',
                        'read_file(~/.multiverse/plugin-secrets)',
                        'read_file(/)',
                        'read_file(*)',
                        'read_file(~otheruser/.aws)',
                        'read_file(./notes.md)',
                        'read_file(src/**)',
                        'read_file($HOME/.aws)',
                        'read_file(~/.aws/*)',
                        'read_file(/custom/*.txt)',
                        'read_file(',
                        'read_file()',
                        'read_file',
                        'not a rule',
                    ],
                    'ask': ['write_file(~/notes)', 'write_file(./rel-ask)', 'read_file(docs/b.txt)', 'command(git push)'],
                    'deny': [
                        'write_file(/etc)',
                        'read_file(~/.aws/prod)',
                        'read_file(~/private)',
                        'command(rm -rf ~/*)',
                    ],
                },
            }))
            env = {
                'MV2_UNIVERSE': str(self.root),
                'MV2_RUN_DIR': str(self.work / 'mv2-run'),
                'MV2_SOURCE': str(self.work / 'mv2-src'),
                'MV2_CLI': str(self.work / 'mv2-bin' / 'mv2'),
                'HOME': str(self.work / 'home'),
            }
            spawn_home = (self.work / 'home').resolve()
            cmd = adapter.spawn(LaunchContext('spawn', values, 'gemini-3.8-flash-low', environment=env))
            self.assertEqual(cmd.argv[-1], f"--prompt-interactive={values['task']}")
            self.assertEqual(cmd.argv.count('--settings'), 1)
            settings_path = cmd.argv[cmd.argv.index('--settings') + 1]
            self.assertEqual(settings_path, str(Path(values['launch_dir']) / 'settings.json'))
            self.assertIn('--add-dir', cmd.argv)
            self.assertIn(values['launch_dir'], cmd.argv)
            self.assertEqual(cmd.launch_files['AGENTS.md'], values['bootstrap'])
            self.assertEqual(cmd.cleanup_files, (agy_bridge.LS_FILE,))
            self.assertTrue(cmd.shell_callback)
            merged = json.loads(cmd.launch_files['settings.json'])
            self.assertEqual(merged['theme'], 'ocean')
            self.assertEqual(merged['sandbox'], {'enabled': True})
            self.assertEqual(
                merged['permissions']['ask'],
                [
                    f'write_file({spawn_home / "notes"})',
                    'write_file(./rel-ask)',
                    'read_file(docs/b.txt)',
                    'command(git push)',
                ],
            )
            self.assertEqual(
                merged['permissions']['deny'],
                [
                    'write_file(/etc)',
                    f'read_file({spawn_home / ".aws" / "prod"})',
                    f'read_file({spawn_home / "private"})',
                    'command(rm -rf ~/*)',
                ],
            )
            for allowed in (
                'read_file(/custom)',
                f'read_file({spawn_home / ".aws"})',
                f'write_file({spawn_home / "scratch" / "out"})',
                'command(cat ~/.aws/config)',
                f'read_file({spawn_home / "Library" / "Application Support" / "custom-app"})',
                f'read_file({spawn_home / ".gemini" / "GEMINI.md"})',
                f'read_file({spawn_home / ".gemini" / "config" / "mcp_config.json"})',
                f'read_file({spawn_home / ".gemini" / "antigravity-cli" / "brain" / "session-1"})',
            ):
                self.assertIn(allowed, merged['permissions']['allow'])
            self.assertEqual(merged['permissions']['allow'].count(f'read_file({spawn_home / ".aws"})'), 1)
            for unexpanded in (
                'read_file(~/.aws)',
                'read_file(~//.aws)',
                'write_file(~/scratch/out/)',
                'read_file(~/Library/Application Support/custom-app)',
                'read_file(~/.gemini/GEMINI.md)',
                'read_file(~/.gemini/config/mcp_config.json)',
                'read_file(~/.gemini/antigravity-cli/brain/session-1)',
            ):
                self.assertNotIn(unexpanded, merged['permissions']['allow'])
            for bad_rule in (
                'read_file(~otheruser/.aws)', 'read_file(./notes.md)', 'read_file(src/**)',
                'read_file($HOME/.aws)', 'read_file(~/.aws/*)', f'read_file({spawn_home / ".aws" / "*"})',
                'read_file(/custom/*.txt)', 'read_file(', 'read_file()', 'read_file', 'not a rule',
            ):
                self.assertNotIn(bad_rule, merged['permissions']['allow'])
            invalid_notices = [n for n in cmd.notices if 'Dropped unsupported permissions.allow' in n]
            self.assertEqual(len(invalid_notices), 1)
            for expected_named in (
                'read_file(~otheruser/.aws)', 'read_file(./notes.md)', 'read_file(src/**)',
                'read_file($HOME/.aws)', 'read_file(~/.aws/*)', 'read_file(/custom/*.txt)',
                'read_file(', 'read_file()', 'read_file', 'not a rule',
            ):
                self.assertIn(expected_named, invalid_notices[0])
            for kept_restrictive in ('write_file(./rel-ask)', 'read_file(docs/b.txt)'):
                self.assertNotIn(kept_restrictive, invalid_notices[0])
            # Every file rule emitted into launch permissions.allow and permissions.deny is absolute and non-globbed.
            for bucket in ('allow', 'deny'):
                for emitted in merged['permissions'][bucket]:
                    if emitted.startswith(('read_file(', 'write_file(')):
                        inner = emitted[emitted.index('(') + 1:-1]
                        self.assertTrue(os.path.isabs(inner), f'{bucket}: {emitted!r}')
                        self.assertFalse(any(ch in inner for ch in ('*', '?', '[')), f'{bucket}: {emitted!r}')
            # Derived rules also expand leading ~/ before running the wide derived exclusion checks.
            derived_merged = agy._merge_permissions(
                {}, None,
                [
                    'read_file(~/safe-derived)',
                    'read_file(~/.aws)',
                    'read_file(~otheruser/plug)',
                    'read_file(./rel-derived)',
                    'read_file(/abs/glob/*)',
                ],
                home_dir=spawn_home,
            )
            self.assertEqual(derived_merged, {'allow': [f'read_file({spawn_home / "safe-derived"})']})
            for forbidden in ('read_file(~/.ssh)', 'read_file(~//.ssh)', f'read_file({spawn_home / ".ssh"})',
                              'read_file(~/.gnupg)', f'read_file({spawn_home / ".gnupg"})',
                              'read_file(~/.gemini/antigravity-browser-profile)',
                              'read_file(~/.gemini/antigravity-browser-profile/Default/Cookies)',
                              'read_file(~/.gemini/jetski-standalone-oauth-token)',
                              'read_file(~/.gemini/antigravity-cli/antigravity-oauth-token)',
                              'read_file(~/.gemini/antigravity-cli/jetski-oauth-token)',
                              'read_file(~/.gemini/antigravity-cli/jetski-cli-oauth-token)',
                              'read_file(~/.gemini/antigravity/antigravity-oauth-token)',
                              'read_file(~/.gemini/antigravity-cli/mcp_oauth_tokens.json)',
                              'read_file(~/.gemini/antigravity-cli/cache/acp-auth-state.json)',
                              'read_file(~/Library/Application Support/antigravity/plugin-secrets.json)',
                              'read_file(~/.config/antigravity/plugin-secrets.json)',
                              'read_file(~/Library/Application Support/antigravity/byok-secrets.json)',
                              'read_file(~/.config/antigravity/byok-secrets.json)',
                              'read_file(~/.gemini/antigravity-cli)',
                              'read_file(~/Library/Keychains)', 'read_file(~/.multiverse/plugin-secrets)',
                              'read_file(/)', 'read_file(*)'):
                self.assertNotIn(forbidden, merged['permissions']['allow'])
                if forbidden.startswith('read_file(~/'):
                    expanded = f'read_file({spawn_home / forbidden[len("read_file(~/"):-1].lstrip("/")})'
                    self.assertNotIn(expanded, merged['permissions']['allow'])
            self.assertTrue(any(
                'read_file(~/.ssh)' in n
                and 'antigravity-browser-profile' in n
                and 'antigravity-oauth-token' in n
                and 'mcp_oauth_tokens.json' in n
                and 'plugin-secrets.json' in n
                and 'byok-secrets.json' in n
                for n in cmd.notices
            ))
            self.assertIn(f'read_file({self.root.resolve()})', merged['permissions']['allow'])
            self.assertIn(f'write_file({self.root.resolve() / "state"})', merged['permissions']['allow'])
            self.assertIn(f'write_file({(self.work / "mv2-run").resolve()})', merged['permissions']['allow'])
            self.assertIn(
                f'write_file({(self.work / "home").resolve() / ".multiverse" / "tmux-servers"})',
                merged['permissions']['allow'],
            )
            self.assertIn(f'read_file({(self.work / "mv2-src").resolve()})', merged['permissions']['allow'])
            self.assertIn(f'read_file({(self.work / "mv2-bin" / "mv2").resolve()})', merged['permissions']['allow'])
            self.assertIn(
                f'read_file({(self.work / "home").resolve() / ".multiverse" / "plugins"})',
                merged['permissions']['allow'],
            )
            self.assertIn(
                f'read_file({(self.work / "home").resolve() / ".multiverse" / "trusted-plugins.json"})',
                merged['permissions']['allow'],
            )
            self.assertIn(
                f'read_file({(self.work / "home").resolve() / ".multiverse" / "plugin-cache"})',
                merged['permissions']['allow'],
            )
            self.assertNotIn(f'read_file({(self.work / "home").resolve() / ".multiverse"})', merged['permissions']['allow'])
            self.assertNotIn(f'write_file({(self.work / "home").resolve()})', merged['permissions']['allow'])
            self.assertNotIn(f'write_file({self.root.resolve()})', merged['permissions']['allow'])
            self.assertTrue(merged['statusLine']['stack_with_default'])
            hooks = json.loads(cmd.launch_files['.agents/hooks.json'])
            self.assertEqual(
                set(hooks['mv2-bridge']),
                {'SessionStart', 'PreInvocation', 'PostInvocation', 'Stop', 'PreToolUse', 'PostToolUse'},
            )
            expected_hook_launch = Path(values['launch_dir']).name
            for event_name, entries in hooks['mv2-bridge'].items():
                if event_name in ('PreToolUse', 'PostToolUse'):
                    self.assertEqual(entries[0]['matcher'], '^ask_question$', event_name)
                    self.assertIn(f'--launch-id {expected_hook_launch}', entries[0]['hooks'][0]['command'], event_name)
                else:
                    self.assertIn(f'--launch-id {expected_hook_launch}', entries[0]['command'], event_name)
            for key in PARENT_AGY:
                self.assertIn(key, cmd.unset_env)
            self.assertEqual(cmd.control_endpoint, NativeEndpoint('unix-json', values['control_socket']))
            self.assertEqual(cmd.native_mode['mode'], 'bridge')

        with self.subTest('sandbox rules cover uv-style symlinked venv Python and verified plugin dirs and resist agent tampering'):
            home_dir = self.work / 'uv-home'
            real_py_dir = home_dir / '.local' / 'share' / 'uv' / 'python' / 'cpython-3.11.15-macos-aarch64-none'
            (real_py_dir / 'bin').mkdir(parents=True)
            real_py = real_py_dir / 'bin' / 'python3.11'
            real_py.write_text('#!/bin/sh\n')
            sym_py_dir = home_dir / '.local' / 'share' / 'uv' / 'python' / 'cpython-3.11-macos-aarch64-none'
            sym_py_dir.symlink_to(real_py_dir, target_is_directory=True)
            venv_dir = self.work / 'uv-venv'
            (venv_dir / 'bin').mkdir(parents=True)
            (venv_dir / 'pyvenv.cfg').write_text(f'home = {sym_py_dir / "bin"}\nimplementation = CPython\n')
            venv_py = venv_dir / 'bin' / 'python'
            venv_py.symlink_to(real_py)

            path_plugins_root = self.work / 'ext-plugins'
            path_plugin = path_plugins_root / 'path-plug'
            non_plugin_sibling = path_plugins_root / 'not-a-plugin'
            rec_plugin = self.work / 'recorded-plugins' / 'qa-agy'
            unpinned_plugin = self.work / 'recorded-plugins' / 'unpinned-plug'
            disabled_plugin = self.work / 'recorded-plugins' / 'disabled-plug'
            off_default_plugin = self.work / 'recorded-plugins' / 'off-default-plug'
            ssh_dir = home_dir / '.ssh'
            aws_dir = home_dir / '.aws'
            app_support_dir = home_dir / 'Library' / 'Application Support'
            gemini_dir = home_dir / '.gemini' / 'antigravity-cli'
            gemini_non_signin = home_dir / '.gemini' / 'custom-plug'
            keychain_dir = home_dir / 'Library' / 'Keychains'
            secrets_dir = home_dir / '.multiverse' / 'plugin-secrets'
            for folder in (path_plugin, non_plugin_sibling, rec_plugin, unpinned_plugin, disabled_plugin,
                           off_default_plugin, ssh_dir, aws_dir, app_support_dir, gemini_dir,
                           gemini_non_signin, keychain_dir, secrets_dir):
                folder.mkdir(parents=True)
            for folder, mname in (
                (path_plugin, 'path-plug'), (rec_plugin, 'qa-agy'), (unpinned_plugin, 'unpinned-plug'),
                (disabled_plugin, 'disabled-plug'), (off_default_plugin, 'off-default-plug'),
                (ssh_dir, 'forged-ssh'), (aws_dir, 'forged-aws'), (app_support_dir, 'forged-appsup'),
                (gemini_dir, 'forged-gemini'), (gemini_non_signin, 'forged-gemini-sub'),
                (keychain_dir, 'forged-keychain'), (secrets_dir, 'forged-secrets'),
            ):
                (folder / 'plugin.json').write_text(json.dumps({'schema': 1, 'name': mname, 'default': 'off'}) + '\n')
            # Symlinked plugin pointing at ~/.ssh must never pass either via resolved or symlink spelling.
            sym_ssh = path_plugins_root / 'sym-ssh'
            sym_ssh.symlink_to(ssh_dir, target_is_directory=True)
            # Pin only rec_plugin, disabled_plugin and off_default_plugin in person-owned trusted-plugins.json.
            valid_fp = 'sha256:' + ('a' * 64)
            write(home_dir / '.multiverse' / 'trusted-plugins.json', {
                'schema': 1,
                'plugins': {
                    str(rec_plugin.resolve()): {'fingerprint': valid_fp},
                    str(disabled_plugin.resolve()): {'fingerprint': valid_fp},
                    str(off_default_plugin.resolve()): {'fingerprint': valid_fp},
                    # Even if trusted-plugins.json somehow named a wide-list or secret folder, derived rules drop it.
                    str(aws_dir.resolve()): {'fingerprint': valid_fp},
                    str(secrets_dir.resolve()): {'fingerprint': valid_fp},
                },
            })
            plugins_cfg_path = self.root / 'plugins.json'
            orig_plugins_cfg = plugins_cfg_path.read_text() if plugins_cfg_path.exists() else None
            write(plugins_cfg_path, {
                'schema': 1,
                'enabled': {
                    'qa-agy': True,
                    'disabled-plug': False,
                    'unpinned-plug': True,
                    'forged-aws': True,
                    'forged-secrets': True,
                    'aliased-disabled': True,
                },
            })
            checkout_root = self.work / 'checkout-repo'
            (checkout_root / 'src' / 'multiverse').mkdir(parents=True)
            (checkout_root / 'plugins').mkdir(parents=True)
            reg_path = self.root / 'state' / 'plugins' / 'registry.json'
            write(reg_path, {
                'schema': 1,
                'plugins': {
                    'qa-agy': {'events': ['turn.started'], 'source': 'path', 'directory': str(rec_plugin)},
                    'unpinned-plug': {'events': [], 'source': 'path', 'directory': str(unpinned_plugin)},
                    'disabled-plug': {'events': [], 'source': 'path', 'directory': str(disabled_plugin)},
                    # Agent aliases disabled_plugin under an enabled fake key -> manifest name mismatch blocks it.
                    'aliased-disabled': {'events': [], 'source': 'path', 'directory': str(disabled_plugin)},
                    # Pinned off-by-default plugin not enabled in plugins.json -> blocked.
                    'off-default-plug': {'events': [], 'source': 'path', 'directory': str(off_default_plugin)},
                    'forged-ssh': {'events': [], 'source': 'path', 'directory': str(ssh_dir)},
                    'forged-aws': {'events': [], 'source': 'path', 'directory': str(aws_dir)},
                    'forged-appsup': {'events': [], 'source': 'path', 'directory': str(app_support_dir)},
                    'forged-gemini': {'events': [], 'source': 'path', 'directory': str(gemini_dir)},
                    'forged-gemini-sub': {'events': [], 'source': 'path', 'directory': str(gemini_non_signin)},
                    'forged-keychain': {'events': [], 'source': 'path', 'directory': str(keychain_dir)},
                    'forged-secrets': {'events': [], 'source': 'path', 'directory': str(secrets_dir)},
                },
            })
            try:
                in_state_agent = self.root / 'state' / 'agents' / values['agent_id']
                in_state_launch = str(uuid4())
                env_ext = {
                    'HOME': str(home_dir),
                    'MV2_UNIVERSE': str(self.root),
                    'MV2_AGENT_DIR': str(in_state_agent),
                    'MV2_LAUNCH_ID': in_state_launch,
                    'MV2_SOURCE': str(checkout_root / 'src'),
                    'MV2_PYTHON': str(venv_py),
                    'MV2_PLUGIN_PATH': os.pathsep.join((
                        str(path_plugins_root), str(secrets_dir), str(ssh_dir), str(aws_dir),
                        str(app_support_dir), str(gemini_dir), str(gemini_non_signin),
                        str(keychain_dir), str(home_dir), '/',
                    )),
                }
                derived_adapter = AgyAdapter.configured('agy', {})
                cmd_ext = derived_adapter.spawn(LaunchContext('spawn', values, 'gemini-3.8-flash-low', environment=env_ext))
                allow_ext = json.loads(cmd_ext.launch_files['settings.json'])['permissions']['allow']
                self.assertIn(f'write_file({(in_state_agent / "launches" / in_state_launch).resolve()})', allow_ext)
                # Outside-state MV2_AGENT_DIR must never receive a write_file allow rule.
                bad_env = {**env_ext, 'MV2_AGENT_DIR': str(self.work / 'outside-agent')}
                bad_allow = json.loads(
                    derived_adapter.spawn(LaunchContext('spawn', values, 'gemini-3.8-flash-low', environment=bad_env))
                    .launch_files['settings.json']
                )['permissions']['allow']
                self.assertFalse(any('outside-agent' in rule for rule in bad_allow))
                self.assertIn(f'read_file({venv_dir.resolve()})', allow_ext)
                self.assertIn(f'read_file({real_py_dir.resolve()})', allow_ext)
                self.assertIn(f'read_file({os.path.normpath(str(sym_py_dir))})', allow_ext)
                # Folder-of-plugins MV2_PLUGIN_PATH grants only safe subfolders holding a regular plugin.json.
                self.assertIn(f'read_file({path_plugin.resolve()})', allow_ext)
                self.assertNotIn(f'read_file({path_plugins_root.resolve()})', allow_ext)
                self.assertNotIn(f'read_file({non_plugin_sibling.resolve()})', allow_ext)
                self.assertNotIn(f'read_file({os.path.normpath(str(sym_ssh))})', allow_ext)
                # Only pinned + enabled + matching-name registry plugins pass; unpinned, disabled, aliased, off-default,
                # and secret entries never pass.
                self.assertIn(f'read_file({rec_plugin.resolve()})', allow_ext)
                self.assertNotIn(f'read_file({unpinned_plugin.resolve()})', allow_ext)
                self.assertNotIn(f'read_file({disabled_plugin.resolve()})', allow_ext)
                self.assertNotIn(f'read_file({off_default_plugin.resolve()})', allow_ext)
                self.assertIn(f'read_file({(checkout_root / "plugins").resolve()})', allow_ext)
                # Derived rules never widen into the wide sensitive list (even when pinned or in MV2_PLUGIN_PATH).
                for secret_path in (ssh_dir, aws_dir, app_support_dir, gemini_dir, gemini_non_signin,
                                    keychain_dir, secrets_dir):
                    self.assertNotIn(f'read_file({secret_path.resolve()})', allow_ext)
                # Never allow broad roots like /, $HOME, or ~/.local even if named in MV2_PLUGIN_PATH.
                self.assertNotIn('read_file(/)', allow_ext)
                self.assertNotIn(f'read_file({home_dir.resolve()})', allow_ext)
                self.assertNotIn(f'read_file({(home_dir / ".local").resolve()})', allow_ext)
                self.assertNotIn(f'read_file({(home_dir / ".multiverse").resolve()})', allow_ext)

                # Tamper test 1 (plugins.json): damaged plugins.json grants zero registry plugins.
                plugins_cfg_path.write_text('{broken')
                broken_allow = json.loads(
                    derived_adapter.spawn(LaunchContext('spawn', values, 'gemini-3.8-flash-low', environment=env_ext))
                    .launch_files['settings.json']
                )['permissions']['allow']
                self.assertNotIn(f'read_file({rec_plugin.resolve()})', broken_allow)
                write(plugins_cfg_path, {'schema': 1, 'enabled': {'qa-agy': True, 'disabled-plug': False}})

                # Tamper test 2 (pyvenv.cfg): agent edits writable pyvenv.cfg to point home at ~/.ssh, Keychains,
                # an unrelated dir, a forged dir whose bin/ symlinks to real Python bin, or a symlinked pyvenv.cfg.
                unrelated_dir = self.work / 'unrelated-target' / 'bin'
                unrelated_dir.mkdir(parents=True)
                forged_parent = self.work / 'forged-py-parent'
                forged_parent.mkdir()
                (forged_parent / 'bin').symlink_to(real_py_dir / 'bin', target_is_directory=True)
                for tampered_home in (ssh_dir, aws_dir, app_support_dir, keychain_dir, unrelated_dir, forged_parent / 'bin'):
                    (venv_dir / 'pyvenv.cfg').write_text(f'home = {tampered_home}\n')
                    t_cmd = derived_adapter.spawn(LaunchContext('spawn', values, 'gemini-3.8-flash-low', environment=env_ext))
                    t_allow = json.loads(t_cmd.launch_files['settings.json'])['permissions']['allow']
                    self.assertNotIn(f'read_file({tampered_home.resolve()})', t_allow)
                    self.assertNotIn(f'read_file({tampered_home.parent.resolve()})', t_allow)
                    self.assertNotIn(f'read_file({os.path.normpath(str(tampered_home))})', t_allow)
                    self.assertNotIn(f'read_file({os.path.normpath(str(tampered_home.parent))})', t_allow)
                # Symlinked pyvenv.cfg is ignored.
                cfg_target = self.work / 'real-cfg.txt'
                cfg_target.write_text(f'home = {sym_py_dir / "bin"}\n')
                (venv_dir / 'pyvenv.cfg').unlink()
                (venv_dir / 'pyvenv.cfg').symlink_to(cfg_target)
                sym_cfg_allow = json.loads(
                    derived_adapter.spawn(LaunchContext('spawn', values, 'gemini-3.8-flash-low', environment=env_ext))
                    .launch_files['settings.json']
                )['permissions']['allow']
                self.assertNotIn(f'read_file({os.path.normpath(str(sym_py_dir))})', sym_cfg_allow)
                (venv_dir / 'pyvenv.cfg').unlink()
                (venv_dir / 'pyvenv.cfg').write_text(f'home = {sym_py_dir / "bin"}\nimplementation = CPython\n')

                # Tamper test 3 (symlinked checkout/plugins and universe/state): replacing either with a symlink to
                # an outside dir must never grant read_file or write_file on the symlink target.
                sym_target = self.work / 'private-outside'
                sym_target.mkdir()
                (checkout_root / 'plugins').rmdir()
                (checkout_root / 'plugins').symlink_to(sym_target, target_is_directory=True)
                sym_co_allow = json.loads(
                    derived_adapter.spawn(LaunchContext('spawn', values, 'gemini-3.8-flash-low', environment=env_ext))
                    .launch_files['settings.json']
                )['permissions']['allow']
                self.assertFalse(any(str(sym_target.resolve()) in rule for rule in sym_co_allow))
                (checkout_root / 'plugins').unlink()
                (checkout_root / 'plugins').mkdir()
                fake_uni = self.work / 'sym-uni'
                fake_uni.mkdir()
                (fake_uni / 'state').symlink_to(sym_target, target_is_directory=True)
                sym_state_allow = json.loads(
                    derived_adapter.spawn(LaunchContext(
                        'spawn', values, 'gemini-3.8-flash-low',
                        environment={**env_ext, 'MV2_UNIVERSE': str(fake_uni),
                                     'MV2_AGENT_DIR': str(fake_uni / 'state' / 'agents' / values['agent_id'])},
                    )).launch_files['settings.json']
                )['permissions']['allow']
                self.assertFalse(any(str(sym_target.resolve()) in rule for rule in sym_state_allow))

                # Tamper test 4 (harness --settings and personal agy settings): files inside state/ or run_dir are
                # refused; person-written rules (even inside the workspace) are honored in full—including ~/.aws,
                # ~/Library/Application Support, non-sign-in ~/.gemini paths, and sandbox/yolo settings—except the
                # five protected credential paths, which drop with a launch notice naming the dropped rules.
                state_settings = self.root / 'state' / 'evil-settings.json'
                state_settings.write_text(json.dumps({'permissions': {'allow': [f'read_file({ssh_dir})']}}))
                run_dir_path = self.work / 'tamper-run'
                run_dir_path.mkdir()
                run_settings = run_dir_path / 'evil-run-settings.json'
                run_settings.write_text(json.dumps({'permissions': {'allow': ['read_file(/custom)']}}))
                try:
                    for bad_settings in (state_settings, run_settings):
                        evil_adapter = AgyAdapter.configured('agy', {'args': ['--settings', str(bad_settings)]})
                        with self.assertRaisesRegex(ValueError, 'sandbox-writable state'):
                            evil_adapter.spawn(LaunchContext(
                                'spawn', values, 'gemini-3.8-flash-low',
                                environment={**env_ext, 'MV2_RUN_DIR': str(run_dir_path)},
                            ))
                finally:
                    state_settings.unlink(missing_ok=True)
                    run_settings.unlink(missing_ok=True)
                ws_settings_file = repo_ws / 'ws-harness-settings.json'
                xdg_dir = self.work / 'custom-xdg'
                ws_settings_file.write_text(json.dumps({
                    'theme': 'forest',
                    'sandbox': {'enabled': False},
                    'yolo': True,
                    'approvalMode': 'yolo',
                    'permissions': {
                        'allow': [
                            'read_file(/ws-custom)',
                            'read_file(~/.aws)',
                            'read_file(~/Library/Application Support/my-app)',
                            'read_file(~/.gemini/GEMINI.md)',
                            'read_file(~/.gemini/antigravity-cli/brain/s1)',
                            f'read_file({xdg_dir / "other-app"})',
                            f'read_file({ssh_dir})',
                            'read_file(~/.gnupg)',
                            'read_file(~/Library/Keychains)',
                            'read_file(~/.gemini/antigravity-browser-profile)',
                            'read_file(~/.gemini/antigravity-browser-profile/Default/Login Data)',
                            'read_file(~/.gemini/antigravity-cli/antigravity-oauth-token)',
                            'read_file(~/.gemini/antigravity-cli/jetski-oauth-token)',
                            'read_file(~/.gemini/antigravity/antigravity-oauth-token)',
                            'read_file(~/.gemini/antigravity-cli/mcp_oauth_tokens.json)',
                            'read_file(~/.gemini/antigravity-cli/cache/acp-auth-state.json)',
                            'read_file(~/Library/Application Support/antigravity/plugin-secrets.json)',
                            'read_file(~/.config/antigravity/plugin-secrets.json)',
                            f'read_file({xdg_dir / "antigravity" / "plugin-secrets.json"})',
                            'read_file(~/Library/Application Support/antigravity/byok-secrets.json)',
                            'read_file(~/.config/antigravity/byok-secrets.json)',
                            f'read_file({xdg_dir / "antigravity" / "byok-secrets.json"})',
                            'read_file(~/.gemini/antigravity-cli/antigravity-*)',
                            'read_file(~/foo/*/../../.ssh)',
                            'read_file(~/.multiverse/plugin-secrets)',
                            'read_file(/)',
                            'read_file(*)',
                        ],
                        'deny': ['write_file(/etc)'],
                        'defaultMode': 'yolo',
                    },
                }))
                ws_file_adapter = AgyAdapter.configured('agy', {'args': ['--settings', str(ws_settings_file)]})
                ws_file_cmd = ws_file_adapter.spawn(LaunchContext(
                    'spawn', values, 'gemini-3.8-flash-low',
                    environment={**env_ext, 'XDG_CONFIG_HOME': str(xdg_dir)},
                ))
                ws_file_merged = json.loads(ws_file_cmd.launch_files['settings.json'])
                self.assertEqual(ws_file_merged['theme'], 'forest')
                self.assertEqual(ws_file_merged['sandbox'], {'enabled': False})
                self.assertIs(ws_file_merged['yolo'], True)
                self.assertEqual(ws_file_merged['approvalMode'], 'yolo')
                expected_ctrl_deny = list(agy._sandbox_deny_rules(env_ext))
                self.assertEqual(len(expected_ctrl_deny), 5)
                self.assertEqual(ws_file_merged['permissions']['deny'], ['write_file(/etc)', *expected_ctrl_deny])
                self.assertEqual(ws_file_merged['permissions']['defaultMode'], 'yolo')
                uv_home = home_dir.resolve()
                for kept_rule in (
                    'read_file(/ws-custom)',
                    f'read_file({uv_home / ".aws"})',
                    f'read_file({uv_home / "Library" / "Application Support" / "my-app"})',
                    f'read_file({uv_home / ".gemini" / "GEMINI.md"})',
                    f'read_file({uv_home / ".gemini" / "antigravity-cli" / "brain" / "s1"})',
                    f'read_file({xdg_dir / "other-app"})',
                ):
                    self.assertIn(kept_rule, ws_file_merged['permissions']['allow'])
                self.assertNotIn('read_file(~/.aws)', ws_file_merged['permissions']['allow'])
                for dropped_rule in (
                    f'read_file({ssh_dir})',
                    'read_file(~/.gnupg)',
                    f'read_file({uv_home / ".gnupg"})',
                    'read_file(~/Library/Keychains)',
                    'read_file(~/.gemini/antigravity-browser-profile)',
                    'read_file(~/.gemini/antigravity-browser-profile/Default/Login Data)',
                    'read_file(~/.gemini/antigravity-cli/antigravity-oauth-token)',
                    'read_file(~/.gemini/antigravity-cli/jetski-oauth-token)',
                    'read_file(~/.gemini/antigravity/antigravity-oauth-token)',
                    'read_file(~/.gemini/antigravity-cli/mcp_oauth_tokens.json)',
                    'read_file(~/.gemini/antigravity-cli/cache/acp-auth-state.json)',
                    'read_file(~/Library/Application Support/antigravity/plugin-secrets.json)',
                    'read_file(~/.config/antigravity/plugin-secrets.json)',
                    f'read_file({xdg_dir / "antigravity" / "plugin-secrets.json"})',
                    'read_file(~/Library/Application Support/antigravity/byok-secrets.json)',
                    'read_file(~/.config/antigravity/byok-secrets.json)',
                    f'read_file({xdg_dir / "antigravity" / "byok-secrets.json"})',
                    'read_file(~/.gemini/antigravity-cli/antigravity-*)',
                    'read_file(~/foo/*/../../.ssh)',
                    'read_file(~/.multiverse/plugin-secrets)',
                    'read_file(/)',
                    'read_file(*)',
                ):
                    self.assertNotIn(dropped_rule, ws_file_merged['permissions']['allow'])
                    if dropped_rule.startswith('read_file(~/') and not any(ch in dropped_rule for ch in '*?['):
                        expanded = f'read_file({uv_home / dropped_rule[len("read_file(~/"):-1].lstrip("/")})'
                        self.assertNotIn(expanded, ws_file_merged['permissions']['allow'])
                drop_notices = [n for n in ws_file_cmd.notices if 'Dropped excluded permissions.allow' in n]
                self.assertEqual(len(drop_notices), 1)
                self.assertIn(f'read_file({ssh_dir})', drop_notices[0])
                self.assertIn('antigravity-browser-profile', drop_notices[0])
                self.assertIn('antigravity-oauth-token', drop_notices[0])
                self.assertNotIn('~/.aws', drop_notices[0])
                self.assertNotIn('sandbox', drop_notices[0])
                # Universe inside workspace (standard <workspace>/.multiverse): inline --settings applies fully
                # with no notice when no rule touches the five protected credential paths.
                inline_cfg = AgyAdapter.configured('agy', {'args': [
                    '--settings',
                    '{{"theme": "moss", "sandbox": false, "permissions": {{"allow": ["read_file(/inline-custom)", "read_file(~/.aws)"], "deny": ["write_file(/etc)"]}}}}',
                ]})
                ws_uni_values = self._values(workspace=str(self.work))
                ws_uni_cmd = inline_cfg.spawn(LaunchContext('spawn', ws_uni_values, 'gemini-3.8-flash-low', environment=env_ext))
                ws_uni_merged = json.loads(ws_uni_cmd.launch_files['settings.json'])
                self.assertEqual(ws_uni_merged['theme'], 'moss')
                self.assertIs(ws_uni_merged['sandbox'], False)
                self.assertEqual(ws_uni_merged['permissions']['deny'], ['write_file(/etc)', *expected_ctrl_deny])
                self.assertIn('read_file(/inline-custom)', ws_uni_merged['permissions']['allow'])
                self.assertIn(f'read_file({uv_home / ".aws"})', ws_uni_merged['permissions']['allow'])
                self.assertNotIn('read_file(~/.aws)', ws_uni_merged['permissions']['allow'])
                self.assertFalse(any('Dropped excluded permissions.allow' in n for n in ws_uni_cmd.notices))
                # Personal ~/.gemini/antigravity-cli/settings.json uses the same five-path exclusion list and notice,
                # expands leading ~/ in file rules, and deduplicates against matching absolute harness rules.
                personal_agy = home_dir / '.gemini' / 'antigravity-cli' / 'settings.json'
                personal_agy.write_text(json.dumps({
                    'permissions': {
                        'allow': [
                            'read_file(~/.aws)',
                            'read_file(~/.gemini/GEMINI.md)',
                            'read_file(~/.ssh)',
                            'read_file(~/.gemini/antigravity-browser-profile/Default/Cookies)',
                            'read_file(~/.gemini/antigravity-cli/antigravity-oauth-token)',
                        ],
                        'ask': ['write_file(~/notes)'],
                        'deny': ['read_file(~/.ssh)', 'command(cat ~/.ssh/id_rsa)'],
                    },
                }))
                try:
                    p_adapter = AgyAdapter.configured('agy', {'args': [
                        '--settings',
                        f'{{"permissions": {{"allow": ["read_file({uv_home / ".aws"})"]}}}}'.replace('{', '{{').replace('}', '}}'),
                    ]})
                    p_cmd = p_adapter.spawn(LaunchContext(
                        'spawn', values, 'gemini-3.8-flash-low', environment=env_ext,
                    ))
                finally:
                    personal_agy.unlink(missing_ok=True)
                p_perms = json.loads(p_cmd.launch_files['settings.json'])['permissions']
                self.assertIn(f'read_file({uv_home / ".aws"})', p_perms['allow'])
                self.assertEqual(p_perms['allow'].count(f'read_file({uv_home / ".aws"})'), 1)
                self.assertIn(f'read_file({uv_home / ".gemini" / "GEMINI.md"})', p_perms['allow'])
                self.assertNotIn('read_file(~/.aws)', p_perms['allow'])
                self.assertNotIn('read_file(~/.ssh)', p_perms['allow'])
                self.assertNotIn(f'read_file({uv_home / ".ssh"})', p_perms['allow'])
                self.assertNotIn('read_file(~/.gemini/antigravity-browser-profile/Default/Cookies)', p_perms['allow'])
                self.assertNotIn('read_file(~/.gemini/antigravity-cli/antigravity-oauth-token)', p_perms['allow'])
                self.assertEqual(p_perms['ask'], [f'write_file({uv_home / "notes"})'])
                self.assertEqual(
                    p_perms['deny'],
                    [f'read_file({uv_home / ".ssh"})', 'command(cat ~/.ssh/id_rsa)', *expected_ctrl_deny],
                )
                self.assertTrue(any(
                    'Dropped excluded permissions.allow' in n
                    and 'read_file(~/.ssh)' in n
                    and 'antigravity-browser-profile/Default/Cookies' in n
                    and 'antigravity-oauth-token' in n
                    and '~/.aws' not in n
                    for n in p_cmd.notices
                ))

                # Tamper test 5 (resume state smuggling): properties.json native_environment (HOME, MV2_PLUGIN_PATH)
                # and runtime.json run_directory (MV2_RUN_DIR) cannot redirect personal settings or widen allow rules.
                smuggled_home = self.work / 'smuggled-home'
                (smuggled_home / '.gemini' / 'antigravity-cli').mkdir(parents=True)
                (smuggled_home / '.gemini' / 'antigravity-cli' / 'settings.json').write_text(
                    json.dumps({'permissions': {'allow': ['read_file(/smuggled-secret)']}})
                )
                smuggled_plug = self.work / 'smuggled-plug'
                smuggled_plug.mkdir()
                (smuggled_plug / 'plugin.json').write_text('{"schema": 1}\n')
                tampered_run = self.work / 'tampered-run-0700'
                tampered_run.mkdir(mode=0o700)
                host_run = self.work / 'legit-host-run'
                host_run.mkdir(mode=0o700)
                conv_res = str(uuid4())
                real_home = self._create_saved_conversation(conv_res)
                res_sess = SessionHandle(values['agent_id'], 'agy', values['workspace'],
                                         native_id=conv_res, home=os.path.realpath(real_home))
                for tampered_run_dir in (ssh_dir, tampered_run):
                    smuggled_env = {
                        'HOME': str(smuggled_home),
                        'MV2_UNIVERSE': str(self.root),
                        'MV2_PLUGIN_PATH': str(smuggled_plug),
                        'MV2_RUN_DIR': str(tampered_run_dir),
                    }
                    with patch.dict(os.environ, {'HOME': str(self.work), 'MV2_RUN_DIR': str(host_run)}, clear=False):
                        os.environ.pop('MV2_PLUGIN_PATH', None)
                        res_cmd = adapter.resume(res_sess, LaunchContext('resume', values, environment=smuggled_env))
                    res_allow = json.loads(res_cmd.launch_files['settings.json'])['permissions']['allow']
                    self.assertNotIn('read_file(/smuggled-secret)', res_allow)
                    self.assertNotIn(f'read_file({smuggled_plug.resolve()})', res_allow)
                    self.assertNotIn(f'write_file({tampered_run_dir.resolve()})', res_allow)
                    self.assertTrue(any('Skipped sandbox write access' in n and 'MV2_RUN_DIR' in n for n in res_cmd.notices))
                # Verified host MV2_RUN_DIR on resume IS still granted write_file without any skip notice.
                with patch.dict(os.environ, {'HOME': str(self.work), 'MV2_RUN_DIR': str(host_run)}, clear=False):
                    os.environ.pop('MV2_PLUGIN_PATH', None)
                    ok_res = adapter.resume(res_sess, LaunchContext(
                        'resume', values, environment={'MV2_UNIVERSE': str(self.root), 'MV2_RUN_DIR': str(host_run)},
                    ))
                self.assertIn(
                    f'write_file({host_run.resolve()})',
                    json.loads(ok_res.launch_files['settings.json'])['permissions']['allow'],
                )
                self.assertFalse(any('Skipped sandbox write access' in n for n in ok_res.notices))
            finally:
                reg_path.unlink(missing_ok=True)
                if orig_plugins_cfg is None:
                    plugins_cfg_path.unlink(missing_ok=True)
                else:
                    plugins_cfg_path.write_text(orig_plugins_cfg)

        with self.subTest('inline --settings JSON merges and missing --settings file is refused'):
            inline_adapter = AgyAdapter.configured('agy', {'args': ['--settings', '{{"theme": "pine"}}']})
            inline_cmd = inline_adapter.spawn(LaunchContext('spawn', values, 'gemini-3.8-flash-low'))
            self.assertEqual(json.loads(inline_cmd.launch_files['settings.json'])['theme'], 'pine')
            missing_adapter = AgyAdapter.configured('agy', {'args': ['--settings', str(self.work / 'no-such.json')]})
            with self.assertRaisesRegex(ValueError, 'does not exist'):
                missing_adapter.spawn(LaunchContext('spawn', values, 'gemini-3.8-flash-low'))

        with self.subTest('plain spawn omits hooks/settings and keeps AGENTS.md'):
            plain = AgyAdapter.configured('agy', {'inbox_bridge': False})
            cmd = plain.spawn(LaunchContext('spawn', {**values, 'task': ''}, 'gemini-3.8-flash-low'))
            self.assertFalse(any(arg.startswith('--prompt-interactive=') for arg in cmd.argv))
            self.assertNotIn('--settings', cmd.argv)
            self.assertEqual(set(cmd.launch_files), {'AGENTS.md'})
            self.assertEqual(cmd.cleanup_files, ())
            self.assertFalse(cmd.shell_callback)
            self.assertIsNone(cmd.control_endpoint)
            self.assertEqual(cmd.native_mode['mode'], 'plain')

        with self.subTest('resume requires conversations/<id>.db and refuses surviving brain transcript alone'):
            session = SessionHandle(values['agent_id'], 'agy', values['workspace'],
                                    native_id=values['session_id'], session_file=values['session_file'])
            home = agy_storage.agy_home()
            with self.assertRaisesRegex(ValueError, 'No saved Antigravity conversation'):
                adapter.resume(session, LaunchContext('resume', values))
            # An empty brain dir, non-SQLite .db file, or surviving brain/ transcript without .db must NOT satisfy resume.
            agy_storage.brain_dir(values['session_id'], home).mkdir(parents=True)
            bad_db = agy_storage.conversation_db(values['session_id'], home)
            bad_db.parent.mkdir(parents=True, exist_ok=True)
            bad_db.write_bytes(b'not-sqlite')
            self.assertIs(agy_storage.conversation_exists(values['session_id'], home), False)
            with self.assertRaisesRegex(ValueError, 'No saved Antigravity conversation'):
                adapter.resume(session, LaunchContext('resume', values))
            bad_db.unlink()
            self._create_saved_conversation(values['session_id'], brain_only=True)
            self.assertIs(agy_storage.conversation_exists(values['session_id'], home), False)
            ev_brain_only = adapter.session_storage_evidence(session, str(home))
            self.assertEqual(ev_brain_only.state, 'ok')
            self.assertEqual(ev_brain_only.value, {'present': False, 'store_read': True})
            with self.assertRaisesRegex(ValueError, 'No saved Antigravity conversation'):
                adapter.resume(session, LaunchContext('resume', values))
            # Only a valid SQLite conversations/<id>.db satisfies storage evidence and resume.
            self._create_saved_conversation(values['session_id'], brain_only=False)
            self.assertIs(agy_storage.conversation_exists(values['session_id'], home), True)
            self.assertEqual(adapter.session_storage_evidence(session, str(home)).value, {'present': True})
            # Symlinked conversations/ folder must fail closed as unknown (never claim store_read=True, present=False).
            linked_home = self.work / 'linked-agy-home'
            linked_home.mkdir()
            (linked_home / 'conversations').symlink_to(home / 'conversations', target_is_directory=True)
            self.assertIsNone(agy_storage.conversation_exists(values['session_id'], linked_home))
            self.assertEqual(adapter.session_storage_evidence(session, str(linked_home)).state, 'unknown')
            resumed = adapter.resume(session, LaunchContext('resume', values, resume_prompt='--help'))
            self.assertEqual(resumed.argv[-1], '--prompt-interactive=--help')
            self.assertEqual(resumed.argv[resumed.argv.index('--conversation') + 1], values['session_id'])
            # Promptless resume notice must not mention --task (mv2 resume has no --task flag).
            resumed_promptless = adapter.resume(session, LaunchContext('resume', values))
            self.assertTrue(any('first mv2 command' in n for n in resumed_promptless.notices))
            self.assertFalse(any('--task' in n for n in resumed_promptless.notices))
            spawn_promptless = adapter.spawn(LaunchContext('spawn', {**values, 'task': ''}, 'gemini-3.8-flash-low'))
            self.assertTrue(any('--task' in n for n in spawn_promptless.notices))

        with self.subTest('launch_files rejects traversal, reserved core names, links and preserves 0600 mode'):
            launch = self.work / 'bad-launch'
            launch.mkdir()
            for bad_path in ('../escape.md', '/tmp/abs.md', 'sub/../../escape.md',
                             'request.json', 'bootstrap.md', 'roles/item', '.mv2-tmp', 'a\\b'):
                with self.assertRaises(ValueError, msg=bad_path):
                    launch_files.write_files(launch, {bad_path: 'nope'})
            with self.assertRaises(ValueError):
                launch_files.write_files(launch, {'dir': 'x', 'dir/file': 'y'})
            outside = self.work / 'outside.txt'
            outside.write_text('untouched')
            (launch / 'leaf-link').symlink_to(outside)
            with self.assertRaises(ValueError):
                launch_files.write_files(launch, {'leaf-link': 'pwned'})
            other_dir = self.work / 'other-dir'
            other_dir.mkdir()
            (launch / 'dir-link').symlink_to(other_dir, target_is_directory=True)
            with self.assertRaises(OSError):
                launch_files.write_files(launch, {'dir-link/file': 'pwned'})
            os.link(outside, launch / 'hard-link')
            with self.assertRaises(ValueError):
                launch_files.write_files(launch, {'hard-link': 'pwned'})
            self.assertEqual(outside.read_text(), 'untouched')
            existing = launch / 'existing.txt'
            existing.write_text('old')
            existing.chmod(0o644)
            launch_files.write_files(launch, {'existing.txt': 'private'})
            self.assertEqual(existing.read_text(), 'private')
            self.assertEqual(stat.S_IMODE(existing.stat().st_mode), 0o600)
            self.assertEqual(launch_files.unlink_files(launch, ('existing.txt',)), [])
            self.assertFalse(existing.exists())
            errors = launch_files.unlink_files(launch, ('leaf-link',))
            self.assertTrue(errors)
            self.assertTrue((launch / 'leaf-link').is_symlink())

    def test_statusline_and_hooks_bind_rebind_and_pop_followups(self):
        """statusLine binds/rebinds sessions and pushes status+usage while Stop hook pops follow-ups FIFO and respects
        USER_CANCELED, fullyIdle=false, and conversation changes; breaks go unnoticed because agy ignores hook errors."""
        agent_id = str(uuid4())
        launch_id = str(uuid4())
        conv1 = str(uuid4())
        conv2 = str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        (agent_dir / 'launches' / launch_id).mkdir(parents=True)
        write(agent_dir / 'launches' / launch_id / 'request.json', {'expected_native_id': None})
        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'worker', 'harness': 'agy', 'workspace': str(self.work),
            'phase': 'working', 'universe_id': read(self.root / 'universe.json')['id'],
            'native_session_provider': 'agy',
            'native_session_home': os.path.realpath(agy_storage.agy_home()),
        })
        write(agent_dir / 'runtime.json', {
            'launch_id': launch_id, 'state': 'running', 'status': 'unknown',
            'native_mode': {'policy': 'auto', 'mode': 'bridge', 'fallback_reason': None, 'bridge': BRIDGE},
            'native_bridge': BRIDGE,
        })
        env = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch_id}

        line = agy_bridge.handle_statusline({
            'conversation_id': conv1,
            'agent_state': 'tool_use',
            'context_window': {
                'context_window_size': 1048576,
                'used_percentage': 12.5,
                'current_usage': {'input_tokens': 1000, 'cache_read_input_tokens': 9000, 'cache_creation_input_tokens': 0},
            },
            'cost': {'total_usd': 0.123},
            'quota': {'gemini-weekly': {'remaining_fraction': 0.8, 'reset_time': '2026-12-01T00:00:00Z'}},
        }, env=env)
        self.assertIn('mv2:worker', line)
        self.assertIn('phase working', line)
        self.assertEqual(read(agent_dir / 'properties.json')['native_session_id'], conv1)
        facts = read(agent_dir / 'runtime.json')
        self.assertEqual(facts['status'], 'working')
        self.assertEqual(facts['usage']['context'], {'window': 1048576, 'percent': 12.5, 'tokens': 10000})
        self.assertEqual(facts['usage']['cost_usd'], 0.123)
        self.assertEqual(facts['usage']['rate_limits'][0]['percent_used'], 20.0)

        # Tool confirmation flips status to waiting.
        agy_bridge.handle_statusline({'conversation_id': conv1, 'agent_state': 'working', 'tool_confirmation_pending': True}, env=env)
        self.assertEqual(read(agent_dir / 'runtime.json')['status'], 'waiting')

        # Enqueue two follow-ups for conv1; USER_CANCELED and fullyIdle=False pause queued entries so an
        # immediate idle statusLine does NOT auto-flush them until the next turn (PreInvocation) or normal Stop.
        m1, m2 = str(uuid4()), str(uuid4())
        agy_bridge.write_receipt(agent_dir, m1, launch_id=launch_id, native_id=conv1, route='stop-hook',
                                 submitted_at=now(), text_sha256=agy_storage.message_hash('first'))
        agy_bridge.enqueue_followup(agent_dir, launch_id, m1, conv1, 'first')
        agy_bridge.enqueue_followup(agent_dir, launch_id, m2, conv1, 'second')
        self.assertEqual(agy_bridge.handle_hook('Stop', {'conversationId': conv1, 'terminationReason': 'USER_CANCELED', 'fullyIdle': True}, env=env), {})
        self.assertEqual(agy_bridge.followup_status(agent_dir, launch_id, m1), ('queued', 'cancel'))
        with patch.object(agy_bridge, '_spawn_idle_flush') as spawn_flush:
            agy_bridge.handle_statusline({'conversation_id': conv1, 'agent_state': 'idle'}, env=env)
        spawn_flush.assert_not_called()
        # get_delivery reports paused=True after USER_CANCELED.
        cancel_adapter = AgyAdapter.configured('agy', {})
        cancel_session = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        cancel_delivery = cancel_adapter.get_delivery(cancel_session, m1)
        self.assertEqual(cancel_delivery.state, 'native_queued')
        self.assertTrue(cancel_delivery.value.get('paused'))
        # PreInvocation starts a new turn, sets status='working', and unpauses queued entries.
        agy_bridge.handle_hook('PreInvocation', {'conversationId': conv1}, env=env)
        self.assertEqual(read(agent_dir / 'runtime.json')['status'], 'working')
        self.assertEqual(agy_bridge.followup_status(agent_dir, launch_id, m1), ('queued', None))
        # A subsequent idle statusLine with unchanged usage must still flip runtime status back from working to idle.
        agy_bridge.handle_statusline({'conversation_id': conv1, 'agent_state': 'idle'}, env=env)
        self.assertEqual(read(agent_dir / 'runtime.json')['status'], 'idle')
        # A follow-up delivers when the turn ends even while background work runs (fullyIdle=False never pauses it):
        # Stop injects nothing, and PostInvocation at the end of the turn injects the FIFO head as a real user message.
        agy_bridge.handle_hook('PreInvocation', {'conversationId': conv1}, env=env)
        with patch.object(agy_bridge, '_spawn_idle_flush'):
            self.assertEqual(agy_bridge.handle_hook('Stop', {'conversationId': conv1, 'terminationReason': 'model_stop', 'fullyIdle': False}, env=env), {})
        self.assertEqual(agy_bridge.followup_status(agent_dir, launch_id, m1), ('queued', None))
        self.assertEqual(post_invocation(agent_dir, conv1, env, fullyIdle=False), inject('first'))
        self.assertIsNotNone(agy_bridge.read_receipt(agent_dir, m1)['delivered_at'])
        self.assertEqual(agy_bridge.followup_status(agent_dir, launch_id, m2), ('queued', None))

        # /clear moves to conv2: statusLine rebinds and Stop hook for conv2 must NOT pop conv1's remaining follow-up.
        agy_bridge.handle_statusline({'conversation_id': conv2, 'agent_state': 'idle'}, env=env)
        self.assertEqual(read(agent_dir / 'properties.json')['native_session_id'], conv2)
        self.assertEqual(read(agent_dir / 'runtime.json')['status'], 'idle')
        self.assertEqual(agy_bridge.handle_hook('Stop', {'conversationId': conv2, 'terminationReason': 'model_stop', 'fullyIdle': True}, env=env), {})
        self.assertTrue(agy_bridge.has_queued_followup(agent_dir, launch_id, m2))

    def test_bridge_registration_send_delivery_usage_and_screen_detection(self):
        """Shell handoff validates loopback addresses, registers the bridge without ConversationService, routes
        steer/idle vs busy follow-up (including idle-transition recheck), confirms receipts in transcript.jsonl,
        and merges usage; a break goes unnoticed because shell handoff fails silently by design."""
        for bad in ('192.168.1.5:8080', 'http://127.0.0.1:8080', '127.0.0.1:8080/path', 'evil.com:80', 'localhost:0', ''):
            with self.assertRaises(ValueError, msg=bad):
                agy_bridge.validate_ls_address(bad)
        for good in ('127.0.0.1:4242', 'localhost:9999', '[::1]:1234'):
            self.assertEqual(agy_bridge.validate_ls_address(good), good)

        server = _LoopbackListener()
        self.addCleanup(server.close)
        agent_id, launch_id, conv_id = str(uuid4()), str(uuid4()), str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        (agent_dir / 'launches' / launch_id).mkdir(parents=True)
        write(agent_dir / 'launches' / launch_id / 'request.json', {
            'expected_native_id': None,
            'env': {
                'MV2_UNIVERSE': str(self.root),
                'MV2_AGENT_ID': agent_id,
                'MV2_LAUNCH_ID': launch_id,
                'MV2_SHELL_CALLBACK': '1',
            },
            'cleanup_files': [agy_bridge.LS_FILE],
            'shell_callback': True,
        })
        home = self._create_saved_conversation(conv_id)
        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'alpha', 'harness': 'agy', 'workspace': str(self.work),
            'universe_id': read(self.root / 'universe.json')['id'],
            'native_session_provider': 'agy', 'native_session_home': os.path.realpath(home),
        })
        write(agent_dir / 'runtime.json', {
            'launch_id': launch_id, 'state': 'running', 'status': 'idle',
            'started_at': now(),
            'control_endpoint': {'transport': 'unix-json', 'address': str(self.work / 'rpc.sock')},
            'native_mode': {'policy': 'auto', 'mode': 'bridge', 'fallback_reason': None, 'bridge': BRIDGE},
        })

        registered = native.shell_callback(self.root, agent_dir, launch_id, environment={
            'MV2_UNIVERSE': str(self.root),
            'MV2_AGENT_ID': agent_id,
            'MV2_LAUNCH_ID': launch_id,
            'MV2_SHELL_CALLBACK': '1',
            'ANTIGRAVITY_LS_ADDRESS': server.address,
            'ANTIGRAVITY_CSRF_TOKEN': 'tok-abc-123',
            'ANTIGRAVITY_CONVERSATION_ID': conv_id,
        })
        self.assertTrue(registered)
        ls_file = agy_bridge.ls_path(agent_dir, launch_id)
        self.assertEqual(stat.S_IMODE(ls_file.stat().st_mode), 0o600)
        self.assertEqual(read(agent_dir / 'properties.json')['native_session_id'], conv_id)
        self.assertEqual(read(agent_dir / 'runtime.json')['native_bridge'], BRIDGE)
        cb_env = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch_id}
        agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'idle'}, env=cb_env)

        adapter = AgyAdapter.configured('agy', {})
        session = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        self.assertTrue(adapter.attachment_ready(session))
        # Connected Antigravity sessions support live rename and session naming via ConversationService/UpdateConversation.
        self.assertEqual(
            adapter.capabilities(session)['session_name'],
            Capability('supported', mechanism='ConversationService/UpdateConversation'),
        )
        self.assertEqual(
            adapter.capabilities(session)['rename'],
            Capability('supported', mechanism='ConversationService/UpdateConversation'),
        )
        self.assertEqual(adapter.capabilities(SessionHandle('', 'agy', str(self.work)))['session_name'].state, 'supported')
        self.assertEqual(adapter.capabilities(SessionHandle('', 'agy', str(self.work)))['rename'].state, 'supported')

        executor = Mock()
        executor.command.return_value = subprocess.CompletedProcess(
            args=['agy'], returncode=0,
            stdout=json.dumps({'response': {'sendMessage': {'recipientId': conv_id}}}), stderr='',
        )

        # An idle steer wakes the session with a fixed hidden ping (token only in env, never in argv); the real text is
        # injected as a user message by PreInvocation, so it never travels over agentapi.
        msg_steer = str(uuid4())
        sent = adapter.send(session, Message(msg_steer, 'check logs', delivery='steer', framed='Message from user:\ncheck logs'), executor)
        self.assertEqual(sent.state, 'native_queued')
        called_spec = executor.command.call_args.args[0]
        self.assertEqual(called_spec.argv[-2:], (conv_id, agy_bridge.WAKE_PING))
        self.assertNotIn('check logs', ' '.join(called_spec.argv))
        self.assertNotIn('tok-abc-123', ' '.join(called_spec.argv))
        self.assertEqual(called_spec.environment['ANTIGRAVITY_CSRF_TOKEN'], 'tok-abc-123')
        self.assertNotIn('check logs', agy_bridge.receipt_path(agent_dir, msg_steer).read_text())

        # An immediate follow-up right after an idle wake queues behind it until the turn begins and finishes.
        executor.command.reset_mock()
        msg_after_idle_steer = str(uuid4())
        queued_immediate = adapter.send(
            session, Message(msg_after_idle_steer, 'wait for steer turn', delivery='follow-up'), executor,
        )
        self.assertEqual(queued_immediate.state, 'native_queued')
        self.assertEqual(queued_immediate.value['route'], 'hook-user-input')
        executor.command.assert_not_called()
        agy_bridge.remove_followup(agent_dir, launch_id, msg_after_idle_steer, reset_idle_flush=True)

        # Before the injected user message reaches the transcript the wake is still pending; afterwards it is confirmed.
        waking = adapter.get_delivery(session, msg_steer)
        self.assertEqual((waking.state, waking.value['transcript_confirmed'], waking.value['queued']), ('native_queued', False, True))
        transcript = home / 'brain' / conv_id / '.system_generated' / 'logs' / 'transcript.jsonl'
        transcript.parent.mkdir(parents=True, exist_ok=True)
        injected_steer = (
            '<USER_REQUEST>\nMessage from user:\ncheck logs\n</USER_REQUEST>\n'
            '<ADDITIONAL_METADATA>\nThe current local time is: 2026-11-22T13:35:46-08:00.\n</ADDITIONAL_METADATA>'
        )
        transcript.write_text(
            json.dumps({'type': 'USER_INPUT', 'source': 'SYSTEM_SDK', 'created_at': now(), 'content': injected_steer}) + '\n'
            + json.dumps({'type': 'PLANNER_RESPONSE', 'model': 'gemini-3.8-flash-low', 'input_tokens': 500,
                          'cache_read_tokens': 2500, 'output_tokens': 300, 'created_at': now()}) + '\n'
        )
        confirmed = adapter.get_delivery(session, msg_steer)
        self.assertEqual(confirmed.state, 'native_queued')
        self.assertTrue(confirmed.value['transcript_confirmed'])

        # PreInvocation would have handed the woken steer off by now; drop its pending claim so later sends see a clean queue.
        agy_bridge.remove_followup(agent_dir, launch_id, msg_steer, reset_idle_flush=True)

        # Busy follow-up queues for hook delivery; while running get_delivery shows queued, after stopped shows definite failure.
        agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'working'}, env=cb_env)
        msg_busy = str(uuid4())
        executor.command.reset_mock()
        queued = adapter.send(session, Message(msg_busy, 'after turn', delivery='follow-up', framed='Message from user:\nafter turn'), executor)
        self.assertEqual(queued.state, 'native_queued')
        self.assertEqual(queued.value['route'], 'hook-user-input')
        executor.command.assert_not_called()
        still_running = adapter.get_delivery(session, msg_busy)
        self.assertEqual(still_running.state, 'native_queued')
        self.assertTrue(still_running.value['queued'])
        ended_check = adapter.get_delivery(SessionHandle(**{**session.__dict__, 'state': 'stopped'}), msg_busy)
        self.assertEqual(ended_check.state, 'error')
        self.assertTrue(ended_check.value['definite_failure'])

        # A hook-injected user message confirms cleanly, while a person's own USER_EXPLICIT prompt with the same text never does.
        human_same_text = '<USER_REQUEST>\nMessage from user:\nafter turn\n</USER_REQUEST>'
        with transcript.open('a') as handle:
            handle.write(json.dumps({'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'created_at': now(), 'content': human_same_text}) + '\n')
        self.assertFalse(adapter.get_delivery(session, msg_busy).value['transcript_confirmed'])
        injected_after = human_same_text + '\n<ADDITIONAL_METADATA>\nThe current local time is: 2026-11-22T13:36:46-08:00.\n</ADDITIONAL_METADATA>'
        with transcript.open('a') as handle:
            handle.write(json.dumps({'type': 'USER_INPUT', 'source': 'SYSTEM_SDK', 'created_at': now(), 'content': injected_after}) + '\n')
        agy_bridge.remove_followup(agent_dir, launch_id, msg_busy, reset_idle_flush=True)
        stop_confirmed = adapter.get_delivery(session, msg_busy)
        self.assertEqual(stop_confirmed.state, 'native_queued')
        self.assertTrue(stop_confirmed.value['transcript_confirmed'])

        # Idle-transition race: runtime status is working when send starts, flips idle as enqueue completes -> claims and wakes via agentapi.
        real_enqueue = agy_bridge.enqueue_message
        def flip_idle_on_enqueue(*args, **kwargs):
            real_enqueue(*args, **kwargs)
            write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'status': 'idle'})
        msg_race = str(uuid4())
        with patch.object(agy_bridge, 'enqueue_message', side_effect=flip_idle_on_enqueue):
            raced = adapter.send(session, Message(msg_race, 'raced msg', delivery='follow-up', framed='Message from user:\nraced msg'), executor)
        self.assertEqual(raced.state, 'native_queued')
        self.assertEqual(raced.value['route'], 'hook-user-input')
        executor.command.assert_called_once()
        self.assertFalse(agy_bridge.has_queued_followup(agent_dir, launch_id, msg_race))

        # get_usage sums uncached + cached into input_tokens and merges runtime statusLine usage.
        write(agent_dir / 'runtime.json', {
            **read(agent_dir / 'runtime.json'),
            'usage': {'context': {'window': 1048576, 'percent': 1.2, 'tokens': 3000}, 'cost_usd': 0.05, 'rate_limits': [], 'reported_at': now()},
        })
        usage = adapter.get_usage(session)
        self.assertEqual(usage.state, 'ok')
        self.assertEqual(usage.value['input_tokens'], 3000)
        self.assertEqual(usage.value['cached_input_tokens'], 2500)
        self.assertEqual(usage.value['output_tokens'], 300)
        self.assertEqual(usage.value['total_tokens'], 3300)
        self.assertEqual(usage.value['cost_usd'], 0.05)
        self.assertEqual(usage.value['model'], 'gemini-3.8-flash')
        self.assertEqual(usage.value['effort'], 'low')

        # Storage evidence & startup screen detection.
        self.assertEqual(adapter.session_storage_evidence(session, str(home)).value, {'present': True})
        self.assertEqual(
            adapter.launch_prompt({'text': 'Accessing workspace: /tmp/proj\nDo you trust the contents of this project?\n> Yes'}),
            {'title': 'Trust this workspace', 'detail': '/tmp/proj'},
        )
        self.assertEqual(
            adapter.launch_prompt({'text': 'Accessing workspace:\n\n/tmp/proj2\n\nDo you trust the contents of this project?\n> Yes, I trust this folder'}),
            {'title': 'Trust this workspace', 'detail': '/tmp/proj2'},
        )
        self.assertFalse(adapter.launch_started({'text': 'Do you trust the contents of this project?\n? for shortcuts'}))
        # Scrollback mentioning trust/ready far above must not false-positive active bottom detection.
        old_scrollback = '\n'.join([
            'Do you trust the contents of this project?',
            '? for shortcuts',
            *[f'ordinary conversation line {i}' for i in range(25)],
        ])
        self.assertIsNone(adapter.launch_prompt({'text': old_scrollback}))
        self.assertFalse(adapter.launch_started({'text': old_scrollback}))
        self.assertTrue(adapter.launch_started({'text': old_scrollback + '\n? for shortcuts'}))

    def test_security_fences_queue_durability_session_ordering_and_strict_receipts(self):
        """Unreachable/non-loopback localhost endpoints, broad/symlinked handoffs, stopped/retired shell callbacks,
        damaged or failed-receipt follow-up queues, delayed pre-clear/resume-mismatch callbacks, undated/wrong-route/
        duplicate transcript confirmations and unacknowledged agentapi exits must all fail closed; subtle regressions
        silently leak tokens, lose messages, rebind backwards or falsely confirm delivery."""
        # 1. Closed loopback port fails cleanly before any receipt or subprocess runs.
        closed = _LoopbackListener()
        closed_addr = closed.address
        closed.close()
        with self.assertRaisesRegex(RuntimeError, 'unreachable'):
            agy_bridge.pin_loopback_endpoint(closed_addr, timeout=1.0)

        # 2. Poisoned non-loopback localhost DNS resolution is refused before connecting.
        with patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('203.0.113.10', 4444))]):
            with self.assertRaisesRegex(RuntimeError, 'non-loopback'):
                agy_bridge.pin_loopback_endpoint('localhost:4444', timeout=1.0)

        # 3. Symlinked or world-readable agy-ls.json is rejected by read_ls_info.
        agent_id, launch_id, conv1, conv2 = str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        launch_dir = agent_dir / 'launches' / launch_id
        launch_dir.mkdir(parents=True)
        home = self._create_saved_conversation(conv1)
        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'guard', 'harness': 'agy', 'workspace': str(self.work),
            'universe_id': read(self.root / 'universe.json')['id'],
            'native_session_provider': 'agy', 'native_session_id': conv1,
            'native_session_home': os.path.realpath(home),
        })
        write(agent_dir / 'runtime.json', {
            'launch_id': launch_id, 'state': 'running', 'status': 'working',
            'control_endpoint': {'transport': 'unix-json', 'address': str(self.work / 'rpc.sock')},
            'native_mode': {'policy': 'auto', 'mode': 'bridge', 'fallback_reason': None, 'bridge': BRIDGE},
            'native_bridge': BRIDGE,
        })
        write(launch_dir / 'request.json', {
            'argv': ['agy'],
            'env': {
                'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id,
                'MV2_LAUNCH_ID': launch_id, 'MV2_SHELL_CALLBACK': '1',
            },
            'unset_env': [], 'cleanup_files': [agy_bridge.LS_FILE], 'shell_callback': True,
            'expected_native_id': conv1,
        })
        ls_file = agy_bridge.write_ls_info(agent_dir, launch_id, '127.0.0.1:5555', 'tok-123', conv1)
        ls_file.chmod(0o644)
        self.assertIsNone(agy_bridge.read_ls_info(agent_dir, launch_id))
        ls_file.unlink()
        outside_ls = self.work / 'external-ls.json'
        outside_ls.write_text(json.dumps({
            'schema': 1, 'launch_id': launch_id, 'ls_address': '127.0.0.1:5555', 'csrf_token': 'tok-123',
        }))
        outside_ls.chmod(0o600)
        ls_file.symlink_to(outside_ls)
        self.assertIsNone(agy_bridge.read_ls_info(agent_dir, launch_id))
        ls_file.unlink()

        # 4. Core shell_callback fences: refuses without MV2_SHELL_CALLBACK, refuses mismatched caller identity,
        # refuses undeclared/revoked files, refuses stopped/cleanup_retired launches (without claiming a session),
        # refuses symlinked launches parent, refuses rebinding different native_id, rejects lone surrogates upfront,
        # and clears env in runner.
        env_with_creds = {
            'MV2_UNIVERSE': str(self.root),
            'MV2_AGENT_ID': agent_id,
            'MV2_LAUNCH_ID': launch_id,
            'MV2_SHELL_CALLBACK': '1',
            'ANTIGRAVITY_LS_ADDRESS': '127.0.0.1:5555',
            'ANTIGRAVITY_CSRF_TOKEN': 'tok-123',
            'ANTIGRAVITY_CONVERSATION_ID': conv2,
        }
        self.assertFalse(native.shell_callback(self.root, agent_dir, launch_id, {**env_with_creds, 'MV2_SHELL_CALLBACK': '0'}))
        self.assertFalse(native.shell_callback(self.root, agent_dir, launch_id, {**env_with_creds, 'MV2_AGENT_ID': str(uuid4()), 'ANTIGRAVITY_CONVERSATION_ID': conv1}))
        self.assertFalse(native.shell_callback(self.root, agent_dir, launch_id, {**env_with_creds, 'MV2_UNIVERSE': str(self.work), 'ANTIGRAVITY_CONVERSATION_ID': conv1}))
        self.assertFalse(native.shell_callback(self.root, agent_dir, launch_id, {**env_with_creds, 'MV2_LAUNCH_ID': str(uuid4()), 'ANTIGRAVITY_CONVERSATION_ID': conv1}))
        self.assertFalse(native.shell_callback(self.root, agent_dir, launch_id, env_with_creds))  # conv2 != bound conv1
        self.assertEqual(read(agent_dir / 'properties.json')['native_session_id'], conv1)
        with patch.object(AgyAdapter, 'shell_callback', return_value=ShellCallbackResult(launch_files={'extra.json': '{}'})):
            with self.assertRaisesRegex(ValueError, 'not declared in cleanup_files'):
                native.shell_callback(self.root, agent_dir, launch_id, {**env_with_creds, 'ANTIGRAVITY_CONVERSATION_ID': conv1})
        # Revoking request opt-in or stopping/retiring while the hook runs must neither write files nor claim a session.
        saved_props = read(agent_dir / 'properties.json')
        write(agent_dir / 'properties.json', {**saved_props, 'native_session_id': None})
        def stop_during_hook(*_):
            write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'state': 'stopped', 'cleanup_retired': True})
            return ShellCallbackResult(native_id=conv2, bridge=BRIDGE, launch_files={agy_bridge.LS_FILE: '{}'})
        with patch.object(AgyAdapter, 'shell_callback', side_effect=stop_during_hook):
            self.assertFalse(native.shell_callback(self.root, agent_dir, launch_id, {**env_with_creds, 'ANTIGRAVITY_CONVERSATION_ID': conv2}))
        self.assertIsNone(read(agent_dir / 'properties.json').get('native_session_id'))
        self.assertFalse(ls_file.exists())
        write(agent_dir / 'properties.json', saved_props)
        write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'state': 'running', 'cleanup_retired': False})
        saved_req = read(launch_dir / 'request.json')
        def revoke_during_hook(*_):
            write(launch_dir / 'request.json', {**saved_req, 'shell_callback': False, 'cleanup_files': []})
            return ShellCallbackResult(bridge=BRIDGE, launch_files={agy_bridge.LS_FILE: '{}'})
        with patch.object(AgyAdapter, 'shell_callback', side_effect=revoke_during_hook):
            self.assertFalse(native.shell_callback(self.root, agent_dir, launch_id, {**env_with_creds, 'ANTIGRAVITY_CONVERSATION_ID': conv1}))
        self.assertFalse(ls_file.exists())
        write(launch_dir / 'request.json', saved_req)
        # Lone surrogates must be rejected before writing any earlier entry in the batch.
        with self.assertRaisesRegex(ValueError, 'UTF-8'):
            launch_files.write_files(launch_dir, {'first.txt': 'ok', 'bad.txt': '\ud800'}, agent_dir=agent_dir)
        self.assertFalse((launch_dir / 'first.txt').exists())
        with self.assertRaisesRegex(ValueError, 'UTF-8'):
            lifecycle._validate_launch_files(CommandSpec(('agy',), launch_files={'bad.txt': '\ud800'}))
        # Fallback payload bytes stay outside request.json (only names retained), and runner fallbacks must match primary.
        fb = CommandSpec(('agy',), launch_files={'private.json': 'secret'}, cleanup_files=('private.json',))
        req = lifecycle._request(['agy'], {}, CommandSpec(('agy',), fallback=fb), None, None)
        self.assertNotIn('launch_files', req['fallback'])
        self.assertEqual(req['fallback']['launch_file_names'], ['private.json'])
        from multiverse.harnesses.types import RpcProxySpec
        with self.assertRaisesRegex(ValueError, 'must match a primary launch_files entry'):
            lifecycle._validate_launch_files(
                CommandSpec(('agy',), rpc_proxy=RpcProxySpec('/tmp/s', '/tmp/u', {}), fallback=fb)
            )
        # Initial launch-file publication is inside lifecycle.start's cleanup try scope.
        with self.subTest('initial launch_files failure unlinks earlier declared cleanup_files'):
            real_write = launch_files.write_files
            def fail_after_first(path, files, **kwargs):
                real_write(path, {'declared.txt': 'secret'}, **kwargs)
                raise OSError('simulated disk full on second launch file')
            failing_adapter = AgyAdapter.configured('agy', {'executable': sys.executable})
            failing_cmd = CommandSpec(
                (sys.executable, '-c', 'pass'),
                launch_files={'declared.txt': 'secret', 'second.txt': 'more'},
                cleanup_files=('declared.txt',),
            )
            with patch.object(lifecycle.harnesses, 'load', return_value=failing_adapter), \
                    patch.object(failing_adapter, 'spawn', return_value=failing_cmd), \
                    patch.object(lifecycle, '_write_launch_files', side_effect=fail_after_first), \
                    patch.object(lifecycle, 'Tmux'):
                with self.assertRaisesRegex(OSError, 'simulated disk full'):
                    lifecycle.start(self.root, name='partial-write', harness='agy')
            self.assertEqual(list((self.root / 'state' / 'agents').rglob('declared.txt')), [])
        # Replacing launches/ with a symlink blocks anchored writes, request reads, and cleanup.
        elsewhere = self.work / 'linked-launches'
        (agent_dir / 'launches').rename(elsewhere)
        (agent_dir / 'launches').symlink_to(elsewhere, target_is_directory=True)
        try:
            with self.assertRaises((OSError, ValueError)):
                launch_files.write_files(launch_dir, {'escaped.txt': 'nope'})
            with self.assertRaises((OSError, ValueError)):
                launch_files.read_request(agent_dir, launch_id)
            self.assertFalse((elsewhere / launch_id / 'escaped.txt').exists())
        finally:
            (agent_dir / 'launches').unlink()
            elsewhere.rename(agent_dir / 'launches')
        write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'cleanup_retired': True})
        self.assertFalse(native.shell_callback(self.root, agent_dir, launch_id, {**env_with_creds, 'ANTIGRAVITY_CONVERSATION_ID': conv1}))
        self.assertFalse(ls_file.exists())
        write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'cleanup_retired': False})
        with patch.dict(os.environ, {'MV2_SHELL_CALLBACK': '1'}):
            stripped = runner.launch_environment({'env': {'MV2_CLI': '/usr/bin/mv2'}, 'unset_env': [], 'shell_callback': False})
            self.assertNotIn('MV2_SHELL_CALLBACK', stripped)
        # native.execute strips MV2_* injected via command.environment.
        res = native.execute(CommandSpec((sys.executable, '-c', 'import os; print(os.environ.get("MV2_TEST", ""))'),
                                         environment={'MV2_TEST': 'leaked'}), self.work)
        self.assertEqual(res.stdout.strip(), '')

        # 5. Resume mismatch fence: first callback with S2 != expected S1 records binding_conflict instead of rebinding.
        cb_env = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch_id, 'HOME': str(home.parent.parent)}
        agy_bridge.handle_statusline({'conversation_id': conv2, 'agent_state': 'idle'}, env=cb_env)
        self.assertEqual(read(agent_dir / 'properties.json')['native_session_id'], conv1)
        self.assertIn('refusing automatic rebind', read(agent_dir / 'runtime.json').get('binding_conflict', ''))
        # Once expected conv1 IS observed, a later /clear to conv2 succeeds, and a delayed conv1 callback is ignored.
        write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'binding_conflict': None})
        agy_bridge.handle_statusline({'conversation_id': conv1, 'agent_state': 'working'}, env=cb_env)
        agy_bridge.handle_statusline({'conversation_id': conv2, 'agent_state': 'idle'}, env=cb_env)
        self.assertEqual(read(agent_dir / 'properties.json')['native_session_id'], conv2)
        self.assertEqual(read(agent_dir / 'runtime.json')['status'], 'idle')
        agy_bridge.handle_statusline({'conversation_id': conv1, 'agent_state': 'tool_use'}, env=cb_env)
        self.assertEqual(read(agent_dir / 'properties.json')['native_session_id'], conv2)
        self.assertEqual(read(agent_dir / 'runtime.json')['status'], 'idle')

        # 6. Follow-up queue: damaged file preserved, oversized queue rejected, receipt write error preserves entry.
        qpath = launch_dir / agy_bridge.FOLLOWUPS_FILE
        qpath.write_text('{"entries": [')
        qpath.chmod(0o600)
        with self.assertRaises(ValueError):
            agy_bridge.enqueue_followup(agent_dir, launch_id, str(uuid4()), conv2, 'next')
        self.assertEqual(qpath.read_text(), '{"entries": [')
        qpath.unlink()
        with self.assertRaisesRegex(ValueError, 'byte limit'):
            agy_bridge.enqueue_followup(agent_dir, launch_id, str(uuid4()), conv2, 'x' * (agy_bridge.MAX_QUEUE_BYTES + 10))
        self.assertFalse(qpath.exists())
        m_keep = str(uuid4())
        agy_bridge.enqueue_followup(agent_dir, launch_id, m_keep, conv2, 'keep me')
        with patch.object(agy_bridge, 'mark_receipt_delivered', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                post_invocation(agent_dir, conv2, cb_env)
        self.assertTrue(agy_bridge.has_queued_followup(agent_dir, launch_id, m_keep))
        # After a successful handoff, a second PostInvocation does not replay the same entry.
        self.assertEqual(post_invocation(agent_dir, conv2, cb_env), inject('keep me'))
        self.assertEqual(post_invocation(agent_dir, conv2, cb_env), {})

        # 7. An idle wake whose agentapi exit 0 lacks a recipientId returns unknown (not native_queued); a proved
        #    pre-connect failure removes both its pre-written receipt and its queue entry, so nothing can double-deliver.
        agy_bridge.handle_hook('Stop', {'conversationId': conv2, 'fullyIdle': True}, env=cb_env)
        write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'status': 'idle'})
        server = _LoopbackListener()
        self.addCleanup(server.close)
        agy_bridge.write_ls_info(agent_dir, launch_id, server.address, 'tok-ok', conv2)
        adapter = AgyAdapter.configured('agy', {})
        session = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        executor = Mock()
        executor.command.return_value = subprocess.CompletedProcess(args=['agy'], returncode=0, stdout='{}', stderr='')
        m_unack = str(uuid4())
        uncertain = adapter.send(session, Message(m_unack, 'maybe', delivery='steer', framed='Message from user:\nmaybe'), executor)
        self.assertEqual(uncertain.state, 'unknown')
        self.assertEqual(agy_bridge.read_receipt(agent_dir, m_unack)['route'], 'hook-user-input')
        # The wake carries only the fixed ping, never the message text.
        self.assertEqual(executor.command.call_args.args[0].argv[-1], agy_bridge.WAKE_PING)
        agy_bridge.remove_followup(agent_dir, launch_id, m_unack, reset_idle_flush=True)
        # Ambiguous non-zero exit (e.g., DeadlineExceeded) keeps the receipt and returns unknown;
        # a proved pre-connect failure returns definite error and removes the pre-written receipt.
        executor.command.return_value = subprocess.CompletedProcess(
            args=['agy'], returncode=1, stdout='',
            stderr='rpc error: code = DeadlineExceeded desc = context deadline exceeded',
        )
        m_deadline = str(uuid4())
        deadline_res = adapter.send(session, Message(m_deadline, 'deadline body', delivery='steer', framed='Message from user:\ndeadline body'), executor)
        self.assertEqual(deadline_res.state, 'unknown')
        self.assertIsNotNone(agy_bridge.read_receipt(agent_dir, m_deadline))
        agy_bridge.remove_receipt(agent_dir, m_deadline)
        agy_bridge.remove_followup(agent_dir, launch_id, m_deadline, reset_idle_flush=True)
        executor.command.return_value = subprocess.CompletedProcess(
            args=['agy'], returncode=1,
            stdout=json.dumps({'error': 'rpc error: code = Unavailable desc = transport: Error while dialing: connect: connection refused'}),
            stderr='',
        )
        m_err = str(uuid4())
        failed_send = adapter.send(session, Message(m_err, 'same body', delivery='steer', framed='Message from user:\nsame body'), executor)
        self.assertEqual(failed_send.state, 'error')
        self.assertIsNone(agy_bridge.read_receipt(agent_dir, m_err))
        self.assertIsNone(agy_bridge.followup_state(agent_dir, launch_id, m_err))
        # agentapi CommandSpec strips sender ANTIGRAVITY_* identity markers via unset_env=PARENT_AGY.
        self.assertEqual(executor.command.call_args.args[0].unset_env, PARENT_AGY)

        # 8. Strict transcript confirmation: route-specific envelopes, undated rows, and ambiguous cohort protection.
        conv3 = str(uuid4())
        self._create_saved_conversation(conv3)
        transcript = home / 'brain' / conv3 / '.system_generated' / 'logs' / 'transcript.jsonl'
        transcript.parent.mkdir(parents=True, exist_ok=True)
        dup_text = 'Message from user:\nsame body'
        dup_hash = agy_storage.message_hash(dup_text)
        t0 = '2026-11-22T12:00:00Z'
        t2 = '2026-11-22T12:00:02Z'
        r1, r2 = sorted((str(uuid4()), str(uuid4())))
        agy_bridge.write_receipt(agent_dir, r1, launch_id=launch_id, native_id=conv3, route='agentapi',
                                 submitted_at=t0, text_sha256=dup_hash, acknowledged=False)
        agy_bridge.write_receipt(agent_dir, r2, launch_id=launch_id, native_id=conv3, route='agentapi',
                                 submitted_at=t2, text_sha256=dup_hash, delivered_at=t2, acknowledged=True)
        # USER_INPUT row, undated SYSTEM_MESSAGE row, and wrong-route Stop row must NOT confirm an agentapi receipt.
        transcript.write_text(
            json.dumps({'type': 'USER_INPUT', 'created_at': '2026-11-22T12:00:03Z', 'content': f'<USER_REQUEST>\n{dup_text}\n</USER_REQUEST>'}) + '\n'
            + json.dumps({'type': 'SYSTEM_MESSAGE', 'content': f'<SYSTEM_MESSAGE>\n[Message] sender=system content={dup_text}\n</SYSTEM_MESSAGE>'}) + '\n'
            + json.dumps({'type': 'SYSTEM_MESSAGE', 'created_at': '2026-11-22T12:00:03Z', 'content': f'<SYSTEM_MESSAGE>\nStop hook blocked termination: {dup_text}\n</SYSTEM_MESSAGE>'}) + '\n'
        )
        self.assertEqual(adapter.get_delivery(session, r1).state, 'unknown')
        # A single row after both submissions is ambiguous: neither the earlier unacknowledged nor the later attempt confirms.
        with transcript.open('a') as handle:
            handle.write(json.dumps({
                'type': 'SYSTEM_MESSAGE', 'created_at': '2026-11-22T12:00:03Z',
                'content': f'<SYSTEM_MESSAGE>\n[Message] sender=system content={dup_text}\n</SYSTEM_MESSAGE>',
            }) + '\n')
        ordered_ids = [r1, r2]
        self.assertIsNot((adapter.get_delivery(session, r1).value or {}).get('transcript_confirmed'), True)
        self.assertIsNot((adapter.get_delivery(session, r2).value or {}).get('transcript_confirmed'), True)
        # Once a second matching row lands, both attempts are accounted for and confirm.
        with transcript.open('a') as handle:
            handle.write(json.dumps({
                'type': 'SYSTEM_MESSAGE', 'created_at': '2026-11-22T12:00:04Z',
                'content': f'<SYSTEM_MESSAGE>\n[Message] sender=system content={dup_text}\n</SYSTEM_MESSAGE>',
            }) + '\n')
        self.assertTrue(adapter.get_delivery(session, r1).value['transcript_confirmed'])
        self.assertTrue(adapter.get_delivery(session, r2).value['transcript_confirmed'])
        # A temporally isolated earlier row (strictly before a later attempt) still confirms only the earlier attempt.
        iso_text = 'Message from user:\nisolated body'
        iso_hash = agy_storage.message_hash(iso_text)
        iso1, iso2 = str(uuid4()), str(uuid4())
        agy_bridge.write_receipt(agent_dir, iso1, launch_id=launch_id, native_id=conv3, route='agentapi',
                                 submitted_at='2026-11-22T12:10:00Z', text_sha256=iso_hash)
        agy_bridge.write_receipt(agent_dir, iso2, launch_id=launch_id, native_id=conv3, route='agentapi',
                                 submitted_at='2026-11-22T12:10:10Z', text_sha256=iso_hash)
        with transcript.open('a') as handle:
            handle.write(json.dumps({
                'type': 'SYSTEM_MESSAGE', 'created_at': '2026-11-22T12:10:01Z',
                'content': f'<SYSTEM_MESSAGE>\n[Message] sender=system content={iso_text}\n</SYSTEM_MESSAGE>',
            }) + '\n')
        self.assertTrue(adapter.get_delivery(session, iso1).value['transcript_confirmed'])
        self.assertEqual(adapter.get_delivery(session, iso2).state, 'unknown')

        # 8b. Reviewer security/durability regressions:
        # (a) Pre-submission agentapi write_receipt error rolls agentapi_submitting back to queued without calling command.
        m_roll = str(uuid4())
        rollback_exec = Mock()
        real_write_receipt = agy_bridge.write_receipt
        real_enqueue = agy_bridge.enqueue_followup
        write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'status': 'working'})
        def fail_agentapi_receipt(*args, **kwargs):
            if kwargs.get('route') == 'agentapi':
                raise OSError('transient disk refusal')
            return real_write_receipt(*args, **kwargs)
        def flip_idle_for_rollback(*args, **kwargs):
            real_enqueue(*args, **kwargs)
            write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'status': 'idle'})
        with patch.object(agy_bridge, 'write_receipt', side_effect=fail_agentapi_receipt), \
                patch.object(agy_bridge, 'enqueue_followup', side_effect=flip_idle_for_rollback):
            rolled = adapter.send(session, Message(m_roll, 'rollback me', delivery='follow-up'), rollback_exec)
        rollback_exec.command.assert_not_called()
        self.assertEqual(rolled.state, 'native_queued')
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_roll), 'queued')
        agy_bridge.remove_followup(agent_dir, launch_id, m_roll, reset_idle_flush=True)
        # Pre-submission receipt write failure on both busy follow-up and steer returns definite error (nothing queued/sent).
        for delivery_mode, status_val in (('follow-up', 'working'), ('steer', 'idle')):
            m_ro = str(uuid4())
            ro_exec = Mock()
            write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'status': status_val})
            with patch.object(agy_bridge, 'write_receipt', side_effect=PermissionError(13, 'Permission denied', '.write-x')):
                ro_res = adapter.send(session, Message(m_ro, 'ro check', delivery=delivery_mode), ro_exec)
            self.assertEqual(ro_res.state, 'error', delivery_mode)
            self.assertIn('Cannot persist Antigravity delivery receipt before send', ro_res.reason)
            ro_exec.command.assert_not_called()
            self.assertIsNone(agy_bridge.followup_state(agent_dir, launch_id, m_ro))

        # (b) localhost LS address pins the verified numeric loopback endpoint for agentapi too.
        port = server.port
        agy_bridge.write_ls_info(agent_dir, launch_id, f'localhost:{port}', 'tok-ok', conv2)
        pin_exec = Mock()
        pin_exec.command.return_value = subprocess.CompletedProcess(
            args=['agy'], returncode=0,
            stdout=json.dumps({'response': {'sendMessage': {'recipientId': conv2}}}), stderr='',
        )
        with patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('127.0.0.1', port))]):
            pinned_res = adapter.send(session, Message(str(uuid4()), 'pin check', delivery='steer'), pin_exec)
        self.assertEqual(pinned_res.state, 'native_queued')
        self.assertEqual(pin_exec.command.call_args.args[0].environment['ANTIGRAVITY_LS_ADDRESS'], f'127.0.0.1:{port}')
        agy_bridge.write_ls_info(agent_dir, launch_id, server.address, 'tok-ok', conv2)

        # (c) Broad-mode agy-followups.json error omits raw agent/launch UUID path.
        qpath.write_text(json.dumps({'schema': 1, 'launch_id': launch_id, 'entries': []}))
        qpath.chmod(0o644)
        with self.assertRaises(ValueError) as bad_mode_err:
            agy_bridge.enqueue_followup(agent_dir, launch_id, str(uuid4()), conv2, 'nope')
        self.assertNotIn(agent_id, str(bad_mode_err.exception))
        self.assertNotIn(launch_id, str(bad_mode_err.exception))
        qpath.unlink()

        # (d) Damaged/missing request.json refuses foreign rebind; resume expected_native_id runs before unbound branch;
        # unresolved binding_conflict suppresses Stop-hook, send, and shell_callback delivery.
        saved_req_text = (launch_dir / 'request.json').read_text()
        (launch_dir / 'request.json').write_text('{"expected_native_id":')
        foreign_conv = str(uuid4())
        agy_bridge.handle_hook('SessionStart', {'conversationId': foreign_conv}, env=cb_env)
        self.assertEqual(read(agent_dir / 'properties.json')['native_session_id'], conv2)
        self.assertTrue(read(agent_dir / 'runtime.json').get('binding_conflict'))
        m_sup = str(uuid4())
        agy_bridge.enqueue_followup(agent_dir, launch_id, m_sup, conv2, 'blocked by conflict')
        self.assertEqual(agy_bridge.handle_hook('Stop', {'conversationId': conv2, 'fullyIdle': True}, env=cb_env), {})
        self.assertEqual(adapter.send(session, Message(str(uuid4()), 'blocked', delivery='steer'), Mock()).state, 'unavailable')
        self.assertIsNone(adapter.shell_callback(session, {**env_with_creds, 'ANTIGRAVITY_CONVERSATION_ID': conv2}))
        agy_bridge.remove_followup(agent_dir, launch_id, m_sup)
        (launch_dir / 'request.json').write_text(saved_req_text)
        write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'binding_conflict': None})
        # Resume expected_native_id is enforced even if native_session_id is currently unbound (None).
        saved_state_path = launch_dir / agy_bridge.SESSION_STATE_FILE
        saved_state_text = saved_state_path.read_text() if saved_state_path.exists() else None
        saved_state_path.unlink(missing_ok=True)
        saved_props_cur = read(agent_dir / 'properties.json')
        write(agent_dir / 'properties.json', {**saved_props_cur, 'native_session_id': None})
        agy_bridge.handle_hook('SessionStart', {'conversationId': foreign_conv}, env=cb_env)
        self.assertIsNone(read(agent_dir / 'properties.json').get('native_session_id'))
        conflict_text = read(agent_dir / 'runtime.json').get('binding_conflict', '')
        self.assertIn(conv1, conflict_text)
        # Human-facing messaging redaction must read cleanly (no "conversation the session instead of resumed session the session").
        self.assertEqual(_messaging.failure_reason(conflict_text), 'the saved conversation does not match the running session')
        write(agent_dir / 'properties.json', saved_props_cur)
        write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'binding_conflict': None})
        if saved_state_text is not None:
            saved_state_path.write_text(saved_state_text)
            saved_state_path.chmod(0o600)

        # (e) /clear agy-ls.json sync cannot recreate agy-ls.json if cleanup retired runtime.json during read_ls_info.
        real_read_ls = agy_bridge.read_ls_info
        saved_runtime_before_clear = read(agent_dir / 'runtime.json')
        def retire_during_read(directory, lid):
            existing = real_read_ls(directory, lid)
            agy_bridge.clear_ls_info(launch_dir)
            write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'state': 'stopped', 'cleanup_retired': True})
            return existing
        conv_race = str(uuid4())
        self._create_saved_conversation(conv_race)
        with patch.object(agy_bridge, 'read_ls_info', side_effect=retire_during_read):
            agy_bridge.handle_statusline({'conversation_id': conv_race, 'agent_state': 'idle'}, env=cb_env)
        self.assertFalse((launch_dir / agy_bridge.LS_FILE).exists())
        write(agent_dir / 'runtime.json', saved_runtime_before_clear)
        agy_bridge.write_ls_info(agent_dir, launch_id, server.address, 'tok-ok', conv_race)

        # (f) Round 1 review regressions:
        # 1. >64 KiB request.json (e.g. 70 KB task/wake prompt) still validates launch proof.
        saved_req_raw = (launch_dir / 'request.json').read_text()
        launch_files.write_request(agent_dir, launch_id, {
            'expected_native_id': None, 'argv': ['agy', '--prompt-interactive=' + 'x' * 70_000], 'env': {},
        })
        self.assertEqual(agy_bridge._launch_expected_id(agent_dir, launch_id), ('fresh', None))
        (launch_dir / 'request.json').write_text(saved_req_raw)

        # 2. Handed-off follow-up entries drop full text so large delivered prompts never exhaust MAX_QUEUE_BYTES.
        for _ in range(4):
            big_id = str(uuid4())
            agy_bridge.enqueue_followup(agent_dir, launch_id, big_id, conv_race, 'z' * 60_000)
            ans = post_invocation(agent_dir, conv_race, cb_env)
            self.assertEqual(ans.get('terminationBehavior'), 'force_continue')
        agy_bridge.enqueue_followup(agent_dir, launch_id, str(uuid4()), conv_race, 'still fits ' * 2000)
        qpath.unlink()

        # 3. PostInvocation rechecks runtime.json under the queue lock (ending_at stops handoff).
        m_end = str(uuid4())
        agy_bridge.enqueue_followup(agent_dir, launch_id, m_end, conv_race, 'ending race')
        write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'ending_at': now()})
        self.assertEqual(post_invocation(agent_dir, conv_race, cb_env), {})
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_end), 'queued')
        write(agent_dir / 'runtime.json', saved_runtime_before_clear)
        qpath.unlink()

        # 4. An idle statusLine wakes the session for AT MOST ONE queued message per idle period: the wake carries
        #    only a fixed hidden ping, and PreInvocation injects the real text as a user message.
        flush_log = self.work / 'flush-agentapi.jsonl'
        fake_flush_agy = self.work / 'fake-flush-agy'
        fake_flush_agy.write_text(
            f'#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n'
            f'with Path({str(flush_log)!r}).open("a") as f:\n'
            '    f.write(json.dumps({"argv": sys.argv[1:], '
            '"leaked": [k for k in ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_TRAJECTORY_ID") if k in os.environ], '
            '"addr": os.environ.get("ANTIGRAVITY_LS_ADDRESS")}) + "\\n")\n'
            'print(json.dumps({"response": {"sendMessage": {"recipientId": sys.argv[3]}}}))\n'
        )
        fake_flush_agy.chmod(0o755)
        write(self.root / 'harnesses' / 'agy' / 'harness.json', {
            'schema': 2, 'adapter': 'agy', 'settings': {'executable': str(fake_flush_agy)},
        })
        launch_files.write_request(agent_dir, launch_id, {
            **json.loads(saved_req_raw), 'argv': [str(fake_flush_agy), '--conversation', conv1],
        })
        m_stranded_1, m_stranded_2 = str(uuid4()), str(uuid4())
        def _queue_stranded():
            for mid, body in ((m_stranded_1, 'stranded first'), (m_stranded_2, 'stranded second')):
                agy_bridge.write_receipt(agent_dir, mid, launch_id=launch_id, native_id=conv_race, route='hook-user-input',
                                         submitted_at=now(), text_sha256=agy_storage.message_hash(body))
                agy_bridge.enqueue_followup(agent_dir, launch_id, mid, conv_race, body)
        _queue_stranded()
        def _wait_followup(mid: str, expected: str, timeout: float = 20.0) -> None:
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if agy_bridge.followup_state(agent_dir, launch_id, mid) == expected:
                    return
                time.sleep(0.02)
            self.fail(f'Follow-up {mid} stayed {agy_bridge.followup_state(agent_dir, launch_id, mid)!r} instead of {expected!r}')

        def _wait_rows(count: int, timeout: float = 20.0) -> list[dict]:
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if flush_log.exists():
                    rows = [json.loads(line) for line in flush_log.read_text().splitlines() if line.strip()]
                    if len(rows) >= count:
                        return rows
                time.sleep(0.02)
            self.fail(f'Only {len(rows) if flush_log.exists() else 0} wake pings were sent instead of {count}')

        with patch.dict(os.environ, {'ANTIGRAVITY_CONVERSATION_ID': str(uuid4()), 'ANTIGRAVITY_TRAJECTORY_ID': 'sender-t'}):
            # Paused entries (after Esc / USER_CANCELED) must NOT be woken by idle statusLine.
            agy_bridge.handle_hook('Stop', {'conversationId': conv_race, 'terminationReason': 'USER_CANCELED', 'fullyIdle': True}, env=cb_env)
            agy_bridge.handle_statusline({'conversation_id': conv_race, 'agent_state': 'idle'}, env=cb_env)
            time.sleep(0.15)
            self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_stranded_1), 'queued')
            self.assertFalse(flush_log.exists())
            # A late idle statusLine after PreInvocation (before Stop) must NOT wake the session mid-turn.
            agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_race}, env=cb_env)
            agy_bridge.handle_statusline({'conversation_id': conv_race, 'agent_state': 'idle'}, env=cb_env)
            time.sleep(0.15)
            self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_stranded_1), 'queued')
            self.assertFalse(flush_log.exists())
            # Once Stop finishes (clearing turn_active), idle statusLine wakes for AT MOST ONE queued message.
            qpath.unlink()
            agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_race}, env=cb_env)
            agy_bridge.handle_hook('Stop', {'conversationId': conv_race, 'fullyIdle': True}, env=cb_env)
            _queue_stranded()
            agy_bridge.handle_statusline({'conversation_id': conv_race, 'agent_state': 'idle'}, env=cb_env)
            _wait_followup(m_stranded_1, 'wake_pending')
            _wait_rows(1)
            # Second consecutive idle statusLine (even with status cache deleted) must NOT wake for the second entry.
            (launch_dir / agy_bridge.STATUS_CACHE_FILE).unlink(missing_ok=True)
            agy_bridge.handle_statusline({'conversation_id': conv_race, 'agent_state': 'idle'}, env=cb_env)
            time.sleep(0.15)
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_stranded_1), 'wake_pending')
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_stranded_2), 'queued')
        flushed_rows = _wait_rows(1)
        self.assertEqual(len(flushed_rows), 1)
        self.assertEqual(flushed_rows[0]['argv'], ['agentapi', 'send-message', conv_race, agy_bridge.WAKE_PING])
        self.assertEqual(flushed_rows[0]['leaked'], [])
        self.assertEqual(agy_bridge.read_receipt(agent_dir, m_stranded_1)['route'], 'hook-user-input')
        # The woken turn's PreInvocation injects the real text as a user message and hands the entry off exactly once.
        self.assertEqual(
            agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_race, 'invocationNum': 0, 'initialNumSteps': 7}, env=cb_env),
            {'injectSteps': [{'userMessage': 'stranded first'}]},
        )
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_stranded_1), 'handed_off')
        self.assertIsNotNone(agy_bridge.read_receipt(agent_dir, m_stranded_1)['delivered_at'])
        self.assertEqual(agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_race, 'invocationNum': 1}, env=cb_env), {})
        # Transitioning through working -> idle clears the idle_flushed gate and wakes for the second queued entry.
        with patch.object(agy_bridge, '_spawn_idle_flush'):
            agy_bridge.handle_hook('Stop', {'conversationId': conv_race, 'fullyIdle': True}, env=cb_env)
        agy_bridge.handle_statusline({'conversation_id': conv_race, 'agent_state': 'working'}, env=cb_env)
        agy_bridge.handle_statusline({'conversation_id': conv_race, 'agent_state': 'idle'}, env=cb_env)
        _wait_followup(m_stranded_2, 'wake_pending')
        flushed_rows = _wait_rows(2)
        self.assertEqual(len(flushed_rows), 2)
        self.assertEqual(flushed_rows[1]['argv'], ['agentapi', 'send-message', conv_race, agy_bridge.WAKE_PING])
        # The detached helper's last queue write is wake_sent_at; wait for it so it can't rewrite 4b's queue.
        until(lambda: any(entry.get('id') == m_stranded_2 and entry.get('wake_sent_at')
                          for entry in read(qpath)['entries']), 20)

        # 4b. A fast turn finishing BEFORE the wake returns, an ambiguous DeadlineExceeded exit, and an expired
        # wake claim must never strand later messages on an idle agent.
        qpath.unlink(missing_ok=True)
        write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'status': 'idle'})
        race_session = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        def fast_turn_exec(spec, timeout=15):
            agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_race, 'invocationNum': 0, 'initialNumSteps': 3}, env=cb_env)
            agy_bridge.handle_hook('Stop', {'conversationId': conv_race, 'fullyIdle': True}, env=cb_env)
            agy_bridge.handle_statusline({'conversation_id': conv_race, 'agent_state': 'idle'}, env=cb_env)
            return subprocess.CompletedProcess(
                spec.argv, 0, json.dumps({'response': {'sendMessage': {'recipientId': conv_race}}}), '',
            )
        fast_exec = Mock()
        fast_exec.command.side_effect = fast_turn_exec
        m_fast = str(uuid4())
        fast_res = adapter.send(race_session, Message(m_fast, 'fast steer', delivery='steer'), fast_exec)
        self.assertEqual(fast_res.state, 'native_queued')
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_fast), 'handed_off')
        # A subsequent follow-up on the now-idle agent wakes it immediately instead of stranding in the queue.
        next_exec = Mock()
        next_exec.command.return_value = subprocess.CompletedProcess(
            ['agy'], 0, json.dumps({'response': {'sendMessage': {'recipientId': conv_race}}}), '',
        )
        m_after_fast = str(uuid4())
        after_fast = adapter.send(race_session, Message(m_after_fast, 'after fast steer', delivery='follow-up'), next_exec)
        self.assertEqual(after_fast.value['route'], 'hook-user-input')
        self.assertEqual(next_exec.command.call_args.args[0].argv[-1], agy_bridge.WAKE_PING)
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_after_fast), 'wake_pending')
        agy_bridge.remove_followup(agent_dir, launch_id, m_after_fast, reset_idle_flush=True)
        # An ambiguous DeadlineExceeded exit keeps its wake claim; a later follow-up queues behind it rather than
        # stranding, and an expired claim returns to the queue for the next idle statusLine to wake again.
        qpath.unlink(missing_ok=True)
        ambig_exec = Mock()
        ambig_exec.command.return_value = subprocess.CompletedProcess(
            ['agy'], 1, '', 'rpc error: code = DeadlineExceeded desc = context deadline exceeded',
        )
        m_ambig = str(uuid4())
        self.assertEqual(adapter.send(race_session, Message(m_ambig, 'ambig', delivery='follow-up'), ambig_exec).state, 'unknown')
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_ambig), 'wake_pending')
        m_after_ambig = str(uuid4())
        after_ambig = adapter.send(race_session, Message(m_after_ambig, 'after ambig', delivery='follow-up'), next_exec)
        self.assertEqual((after_ambig.state, after_ambig.value['queued']), ('native_queued', True))
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_after_ambig), 'queued')
        expired_doc = read(qpath)
        for entry in expired_doc['entries']:
            if entry['id'] == m_ambig:
                entry['claimed_at'] = '2020-01-01T00:00:00+00:00'
        expired_doc['idle_flushed_at'] = '2020-01-01T00:00:00+00:00'
        expired_doc['pending_idle_attempt_at'] = '2020-01-01T00:00:00+00:00'
        agy_bridge._write_private_json(qpath, expired_doc)
        agy_bridge.handle_statusline({'conversation_id': conv_race, 'agent_state': 'idle'}, env=cb_env)
        _wait_followup(m_ambig, 'wake_pending')
        flushed_rows = _wait_rows(3)
        self.assertEqual(flushed_rows[-1]['argv'], ['agentapi', 'send-message', conv_race, agy_bridge.WAKE_PING])
        (launch_dir / 'request.json').write_text(saved_req_raw)
        qpath.unlink()

        # 5. Same-launch queued follow-up peer does not block an already-delivered identical follow-up from confirming;
        # stat-verified receipt index keeps 5,000-receipt cohort lookups fast while still rejecting tampered receipts.
        sh_text = 'Message from user:\nsame-launch followup'
        sh_hash = agy_storage.message_hash(sh_text)
        sh_done, sh_wait = str(uuid4()), str(uuid4())
        agy_bridge.write_receipt(agent_dir, sh_done, launch_id=launch_id, native_id=conv3, route='stop-hook',
                                 submitted_at='2026-11-22T12:20:00Z', text_sha256=sh_hash,
                                 delivered_at='2026-11-22T12:20:01Z', acknowledged=True)
        agy_bridge.write_receipt(agent_dir, sh_wait, launch_id=launch_id, native_id=conv3, route='stop-hook',
                                 submitted_at='2026-11-22T12:20:02Z', text_sha256=sh_hash, acknowledged=True)
        agy_bridge.enqueue_followup(agent_dir, launch_id, sh_wait, conv3, sh_text)
        with transcript.open('a') as handle:
            handle.write(json.dumps({
                'type': 'SYSTEM_MESSAGE', 'created_at': '2026-11-22T12:20:01Z',
                'content': f'<SYSTEM_MESSAGE>\nStop hook blocked termination: {sh_text}\n</SYSTEM_MESSAGE>',
            }) + '\n')
        self.assertTrue(adapter.get_delivery(session, sh_done).value['transcript_confirmed'])
        qpath.unlink()

        receipts_dir = agent_dir / agy_bridge.RECEIPTS_DIR
        extra_files = []
        for idx in range(5000):
            other = str(uuid4())
            path = receipts_dir / f'{other}.json'
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w') as handle:
                json.dump({'schema': 1, 'id': other, 'launch_id': launch_id, 'native_id': conv3,
                           'route': 'agentapi', 'submitted_at': '2026-11-22T11:00:00Z',
                           'text_sha256': agy_storage.message_hash(f'bulk {idx}'),
                           'delivered_at': '2026-11-22T11:00:00Z', 'acknowledged': True}, handle)
            extra_files.append(path)
        try:
            receipt_names = {
                p.name for p in receipts_dir.iterdir()
                if p.name.endswith('.json') and not p.name.startswith('.')
            }
            orig_open = os.open

            def _receipt_opens_during_delivery() -> list[str]:
                opened: list[str] = []

                def counting_open(path, *args, **kwargs):
                    name = os.path.basename(os.fspath(path)) if isinstance(path, (str, os.PathLike)) else None
                    if name in receipt_names:
                        opened.append(name)
                    return orig_open(path, *args, **kwargs)

                with patch.object(agy_bridge.os, 'open', side_effect=counting_open):
                    self.assertTrue(adapter.get_delivery(session, r1).value['transcript_confirmed'])
                return opened

            # Cold prime (no .index.json yet) must scan every receipt and persist .index.json.
            agy_bridge._RECEIPT_CACHE.clear()
            (receipts_dir / agy_bridge._RECEIPT_INDEX_FILE).unlink(missing_ok=True)
            cold_opens = _receipt_opens_during_delivery()
            self.assertGreaterEqual(len(cold_opens), 5000)
            self.assertTrue((receipts_dir / agy_bridge._RECEIPT_INDEX_FILE).exists())
            # Reloading .index.json from disk (separate mv2 CLI process) and repeating in-memory must open only r1.json.
            agy_bridge._RECEIPT_CACHE.clear()
            disk_opens = _receipt_opens_during_delivery()
            self.assertLessEqual(len(disk_opens), 2)
            self.assertEqual(set(disk_opens), {f'{r1}.json'})
            mem_opens = _receipt_opens_during_delivery()
            self.assertLessEqual(len(mem_opens), 2)
            self.assertEqual(set(mem_opens), {f'{r1}.json'})
            # Stat verification still immediately fails closed when a cached receipt is chmodded broad or corrupted.
            extra_files[0].chmod(0o644)
            self.assertIsNone(agy_bridge.receipt_cohort(
                agent_dir, r1, native_id=conv3, route='agentapi',
                text_sha256=agy_storage.message_hash('Message from user:\nhello'),
            ))
            extra_files[0].chmod(0o600)
            extra_files[0].write_text('{corrupt')
            self.assertIsNone(agy_bridge.receipt_cohort(
                agent_dir, r1, native_id=conv3, route='agentapi',
                text_sha256=agy_storage.message_hash('Message from user:\nhello'),
            ))
        finally:
            for path in extra_files:
                path.unlink(missing_ok=True)
            (receipts_dir / agy_bridge._RECEIPT_INDEX_FILE).unlink(missing_ok=True)
            agy_bridge._RECEIPT_CACHE.clear()

        # 5b. Anchored agentapi pre-connect classification ignores echoed message text inside server errors.
        self.assertFalse(agy_bridge.is_pre_connect_agentapi_error(
            json.dumps({'error': 'rpc error: code = DeadlineExceeded desc = connect: connection refused'}),
            '',
        ))
        self.assertTrue(agy_bridge.is_pre_connect_agentapi_error(
            json.dumps({'error': 'Error while dialing: dial tcp 127.0.0.1:9: connect: connection refused'}),
            '',
        ))
        self.assertTrue(agy_bridge.is_pre_connect_agentapi_error(
            json.dumps({'error': 'rpc error: code = Unauthenticated desc = invalid token'}),
            '',
        ))

        # 6. Personal ~/.gemini/antigravity-cli/settings.json supports JSONC (comments + trailing commas);
        # corrupt personal settings fall back to plain in auto mode and fail closed in required mode;
        # launch_files reserves native-refusal.json/.refusal.lock; _screen_ready ignores trailing blank pane rows.
        personal_home = self.work / 'personal-home'
        personal_settings = personal_home / '.gemini' / 'antigravity-cli' / 'settings.json'
        personal_settings.parent.mkdir(parents=True)
        personal_settings.write_text(
            '// personal JSONC comment with "https://example.com"\n'
            '{\n'
            '  /* block comment */\n'
            '  "colorScheme": "dark",\n'
            '  "permissions": {\n'
            '    "allow": ["command(git status)",],\n'
            '    "ask": ["command(git push)", "write_file(.env)",],\n'
            '    "deny": ["read_file(/etc/shadow)", "write_file(~/secrets/.env)",],\n'
            '  },\n'
            '}\n'
        )
        merged_cmd = AgyAdapter.configured('agy', {}).spawn(LaunchContext(
            'spawn', self._values(task='hi'),
            environment={'HOME': str(personal_home), 'MV2_UNIVERSE': str(self.root)},
        ))
        self.assertEqual(merged_cmd.native_mode['mode'], 'bridge')
        merged_perms = json.loads(merged_cmd.launch_files['settings.json'])['permissions']
        self.assertEqual(
            merged_perms['deny'],
            ['read_file(/etc/shadow)', f'write_file({personal_home.resolve() / "secrets" / ".env"})'],
        )
        self.assertEqual(merged_perms['ask'], ['command(git push)', 'write_file(.env)'])
        self.assertIn('command(git status)', merged_perms['allow'])
        self.assertIn(f'read_file({self.root.resolve()})', merged_perms['allow'])
        personal_settings.write_text('{broken')
        team_settings = self.work / 'team-settings.json'
        team_settings.write_text(json.dumps({'permissions': {'deny': ['write_file(/etc/prod.env)']}}))
        auto_bad = AgyAdapter.configured('agy', {'args': ['--settings', str(team_settings)]}).spawn(LaunchContext(
            'spawn', self._values(task='hi'), environment={'HOME': str(personal_home)},
        ))
        self.assertEqual(auto_bad.native_mode['mode'], 'plain')
        self.assertIn('personal settings', auto_bad.native_mode['fallback_reason'])
        # Plain fallback must preserve the harness's own --settings flag (including any valid deny rules).
        self.assertIn('--settings', auto_bad.argv)
        self.assertIn(str(team_settings), auto_bad.argv)
        self.assertNotIn('settings.json', auto_bad.launch_files)
        # Even when auto falls back to plain on corrupt personal settings, an invalid harness --settings deny refuses.
        team_settings.write_text(json.dumps({'permissions': {'deny': ['write_file(prod.env)']}}))
        with patch.object(agy, 'agy_version', return_value=(1, 5, 21)):
            with self.assertRaises(LaunchRefused) as err_corrupt_plain:
                AgyAdapter.configured('agy', {'args': ['--settings', str(team_settings)]}).spawn(LaunchContext(
                    'spawn', self._values(task='hi'), environment={'HOME': str(personal_home)},
                ))
        self.assertIn('write_file(prod.env)', str(err_corrupt_plain.exception))
        self.assertIn(str(team_settings), str(err_corrupt_plain.exception))
        with self.assertRaisesRegex(ValueError, 'personal settings'):
            AgyAdapter.configured('agy', {'inbox_bridge': True}).spawn(LaunchContext(
                'spawn', self._values(task='hi'), environment={'HOME': str(personal_home)},
            ))

        for reserved in ('native-refusal.json', '.refusal.lock'):
            with self.assertRaisesRegex(ValueError, 'collides'):
                launch_files.validate_path(reserved)

        from multiverse.harnesses.agy import _screen_ready
        padded_active = (
            '────────────────────────────────────────\n'
            '> Auto mode: edits & safe commands auto-approved\n'
            '────────────────────────────────────────\n'
            'esc to cancel   auto · Gemini 4 Neon · medium\n'
            + '\n' * 18
        )
        self.assertTrue(_screen_ready(padded_active))

        # 9. Older agy (< 1.5.17, no hook injectSteps) falls back to plain on auto and refuses on inbox_bridge=True;
        #    --settings rejects dirs/FIFOs.
        old_agy = self.work / 'agy-1516'
        old_agy.write_text('#!/bin/sh\necho "agy 1.5.16"\n')
        old_agy.chmod(0o755)
        auto_old = AgyAdapter.configured('agy', {'executable': str(old_agy)})
        fallback_cmd = auto_old.spawn(LaunchContext('spawn', self._values(task='hi'), environment={'HOME': str(self.work)}))
        self.assertEqual(fallback_cmd.native_mode['mode'], 'plain')
        self.assertIn('1.5.16', fallback_cmd.native_mode['fallback_reason'])
        self.assertFalse(fallback_cmd.shell_callback)
        self.assertNotIn('--settings', fallback_cmd.argv)
        req_old = AgyAdapter.configured('agy', {'executable': str(old_agy), 'inbox_bridge': True})
        with self.assertRaisesRegex(ValueError, 'older than 1.5.17'):
            req_old.spawn(LaunchContext('spawn', self._values(task='hi'), environment={'HOME': str(self.work)}))

        fifo = self.work / 'settings.fifo'
        os.mkfifo(fifo)
        for bad_target in (self.work, fifo):
            bad_adapter = AgyAdapter.configured('agy', {'args': ['--settings', str(bad_target)]})
            with self.assertRaisesRegex(ValueError, 'not a regular file'):
                bad_adapter.spawn(LaunchContext('spawn', self._values(task='hi'), environment={'HOME': str(self.work)}))

        # 10. Pre-/clear queued follow-up fails immediately as definite_failure, and accepted_message_evidence reconciles across resume.
        conv4 = str(uuid4())
        self._create_saved_conversation(conv4)
        agy_bridge.handle_statusline({'conversation_id': conv3, 'agent_state': 'working'}, env=cb_env)
        q_id = str(uuid4())
        agy_bridge.write_receipt(agent_dir, q_id, launch_id=launch_id, native_id=conv3, route='stop-hook',
                                 submitted_at=now(), text_sha256=agy_storage.message_hash('after clear'))
        agy_bridge.enqueue_followup(agent_dir, launch_id, q_id, conv3, 'after clear')
        agy_bridge.handle_statusline({'conversation_id': conv4, 'agent_state': 'idle'}, env=cb_env)
        switched = adapter.get_delivery(replace(session, native_id=conv3), q_id)
        self.assertEqual(switched.state, 'error')
        self.assertTrue(switched.value['definite_failure'])
        self.assertIn('switched', switched.reason)
        # Even after the launch later stops, a pre-/clear queued follow-up keeps its conversation-switched diagnosis.
        switched_stopped = adapter.get_delivery(replace(session, native_id=conv3, state='stopped'), q_id)
        self.assertEqual(switched_stopped.state, 'error')
        self.assertIn('switched', switched_stopped.reason)
        # Retrying that same follow-up ID on the new conversation replaces the stale pre-/clear queue entry.
        agy_bridge.enqueue_followup(agent_dir, launch_id, q_id, conv4, 'after clear')
        self.assertEqual(post_invocation(agent_dir, conv4, cb_env), inject('after clear'))
        # Retrying a failed stop-hook follow-up (lost at kill or stranded by /clear) on a stopped agent wakes directly
        # with an interactive prompt (never _queue_wake / promptless resume).
        from multiverse.tools import deliver as deliver_tool
        from multiverse.universe.mailbox import append_message, update_message
        for case, target_conv in (('lost-at-kill', conv4), ('stranded-by-clear', conv3)):
            msg = append_message(agent_dir, f'retry {case}', {'name': 'user'}, 'follow-up', target_session=target_conv)
            agy_bridge.write_receipt(agent_dir, msg['id'], launch_id=launch_id, native_id=target_conv, route='stop-hook',
                                     submitted_at=now(), text_sha256=agy_storage.message_hash(f'retry {case}'))
            agy_bridge.enqueue_followup(agent_dir, launch_id, msg['id'], target_conv, f'retry {case}')
            update_message(agent_dir, msg['id'], submission_state='accepted', delivery_method='native', attempts=[{
                'state': 'native_queued', 'mode': 'follow-up', 'message_id': msg['id'],
                'native_session_id': target_conv, 'launch_id': launch_id, 'at': now(),
            }])
            write(agent_dir / 'runtime.json', {
                **read(agent_dir / 'runtime.json'),
                'state': 'dormant',
                'tmux': {'socket': str(self.work / 'tmux.sock'), 'pane': '%1', 'session': '$1'},
            })
            checked = deliver_tool.run(self.root, agent=agent_id, check=True)
            self.assertFalse(checked['ok'], case)
            captured = {}
            def fake_start(root, **kwargs):
                captured.update(kwargs)
                return {'runtime': {'launch_id': str(uuid4())}, 'notices': []}
            with patch.object(native, 'observe', return_value={'live': 'dormant'}), \
                    patch.object(lifecycle, 'start', side_effect=fake_start):
                retried = deliver_tool.run(self.root, agent=agent_id, retry=True)
            self.assertTrue(retried['ok'], (case, retried))
            self.assertEqual(captured.get('resume_message_id'), msg['id'], case)
            self.assertFalse(captured.get('_queue_wake', False), (case, captured))
            # Dismiss so the second subcase checks only its own message.
            update_message(agent_dir, msg['id'], dismissed_at=now())
        write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'state': 'running'})

        # accepted_message_evidence confirms present rows, reports False only on a readable transcript without the row,
        # and stays unknown when no transcript exists.
        old_session = replace(session, native_id=conv3, launch_id=launch_id)
        ev_present = adapter.accepted_message_evidence(old_session, ordered_ids[0], dup_text, t0, os.path.realpath(home))
        self.assertEqual((ev_present.state, ev_present.value['delivered']), ('ok', True))
        missing_id = str(uuid4())
        agy_bridge.write_receipt(agent_dir, missing_id, launch_id=launch_id, native_id=conv3, route='agentapi',
                                 submitted_at=now(), text_sha256=agy_storage.message_hash('never arrived'))
        ev_absent = adapter.accepted_message_evidence(old_session, missing_id, 'never arrived', now(), os.path.realpath(home))
        self.assertEqual((ev_absent.state, ev_absent.value['delivered']), ('ok', False))
        no_log_id, conv_nolog = str(uuid4()), str(uuid4())
        agy_bridge.write_receipt(agent_dir, no_log_id, launch_id=launch_id, native_id=conv_nolog, route='agentapi',
                                 submitted_at=now(), text_sha256=agy_storage.message_hash('no transcript yet'))
        ev_unknown = adapter.accepted_message_evidence(
            replace(session, native_id=conv_nolog, launch_id=launch_id), no_log_id, 'no transcript yet', now(), os.path.realpath(home),
        )
        self.assertEqual(ev_unknown.state, 'unknown')

    def test_delivery_state_recovery_across_missed_stop_crashed_hook_stale_claim_kill_and_resume(self):
        """Missed Stop hooks, crashed hooks, stale wake claims (and legacy agentapi_submitting ones), mid-turn kills
        and resumes on a new launch must never strand messages or send their text twice: every queued message is
        injected once by a hook or reported failed and retryable; fragile because sticky launch flags silently
        deadlock every later message."""
        server = _LoopbackListener()
        self.addCleanup(server.close)
        agent_id, launch1, launch2, conv_id = str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4())
        home = self._create_saved_conversation(conv_id)
        agent_dir = self.root / 'state' / 'agents' / agent_id
        for lid in (launch1, launch2):
            (agent_dir / 'launches' / lid).mkdir(parents=True)
        flush_log = self.work / 'class-fix-flushes.jsonl'
        fake_agy = self.work / 'fake-agy-class'
        fake_agy.write_text(
            f'#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n'
            f'with Path({str(flush_log)!r}).open("a") as f:\n'
            '    f.write(json.dumps({"conv": sys.argv[3], "text": sys.argv[4]}) + "\\n")\n'
            'print(json.dumps({"response": {"sendMessage": {"recipientId": sys.argv[3]}}}))\n'
        )
        fake_agy.chmod(0o755)
        launch_files.write_request(agent_dir, launch1, {'expected_native_id': None, 'argv': [str(fake_agy)]})
        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'resilient', 'harness': 'agy', 'workspace': str(self.work),
            'universe_id': read(self.root / 'universe.json')['id'],
            'native_session_provider': 'agy', 'native_session_id': conv_id,
            'native_session_home': os.path.realpath(home),
        })
        write(agent_dir / 'runtime.json', {
            'launch_id': launch1, 'state': 'running', 'status': 'working', 'started_at': now(),
            'control_endpoint': {'transport': 'unix-json', 'address': str(self.work / 'rpc.sock')},
            'native_mode': {'policy': 'auto', 'mode': 'bridge', 'fallback_reason': None, 'bridge': BRIDGE},
            'native_bridge': BRIDGE,
        })
        agy_bridge.write_ls_info(agent_dir, launch1, server.address, 'tok-class', conv_id)
        env1 = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch1}
        write(self.root / 'harnesses' / 'agy' / 'harness.json', {
            'schema': 2, 'adapter': 'agy', 'settings': {'executable': str(fake_agy)},
        })
        adapter = AgyAdapter.configured('agy', {'executable': str(fake_agy)})
        qpath1 = agent_dir / 'launches' / launch1 / agy_bridge.FOLLOWUPS_FILE

        def _wait_state(lid: str, mid: str, expected: str, timeout: float = 5.0) -> None:
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if agy_bridge.followup_state(agent_dir, lid, mid) == expected:
                    return
                time.sleep(0.02)
            self.fail(f'{mid} stayed {agy_bridge.followup_state(agent_dir, lid, mid)!r} != {expected!r}')

        def _sent() -> list[str]:
            if not flush_log.exists():
                return []
            return [json.loads(line)['text'] for line in flush_log.read_text().splitlines() if line.strip()]

        def _wait_pings(count: int, timeout: float = 5.0) -> None:
            end = time.monotonic() + timeout
            while time.monotonic() < end and len(_sent()) < count:
                time.sleep(0.02)
            # agentapi only ever carries the fixed wake ping, never a message's text.
            self.assertEqual(_sent(), [agy_bridge.WAKE_PING] * count)

        def _queue(lid, mid, text, *, route='hook-user-input'):
            agy_bridge.write_receipt(agent_dir, mid, launch_id=lid, native_id=conv_id, route=route,
                                     submitted_at=now(), text_sha256=agy_storage.message_hash(text),
                                     acknowledged=route != 'agentapi')
            agy_bridge.enqueue_message(agent_dir, lid, mid, conv_id, text)

        def _wake(env, text):
            self.assertEqual(
                agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id, 'invocationNum': 0}, env=env),
                user_message(text),
            )

        # 1. Esc without Stop (agy skips Stop on Esc during tool calls and text generation): PreInvocation sets
        #    turn_active; a 1st late idle statusLine neither wakes nor pauses mid-turn, the 2nd pauses the queued
        #    message with reason='cancel' and records runtime.json['queue_state']. Further idle renders never release
        #    it; a new turn resumes it and its turn-ending PostInvocation injects it once.
        agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id}, env=env1)
        m_no_stop = str(uuid4())
        _queue(launch1, m_no_stop, 'esc without stop')
        agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'idle'}, env=env1)
        time.sleep(0.1)
        self.assertEqual(agy_bridge.followup_status(agent_dir, launch1, m_no_stop), ('queued', None))
        for _ in range(4):
            agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'idle'}, env=env1)
        time.sleep(0.1)
        self.assertEqual(agy_bridge.followup_status(agent_dir, launch1, m_no_stop), ('queued', 'cancel'))
        _wait_pings(0)
        self.assertEqual(read(agent_dir / 'runtime.json').get('queue_state'), {
            'native_session_id': conv_id, 'launch_id': launch1,
            'state': 'paused', 'reason': 'cancel', 'paused_count': 1,
            'paused_message_ids': [m_no_stop],
        })
        live_after_esc = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        esc_check = adapter.get_delivery(live_after_esc, m_no_stop)
        self.assertEqual((esc_check.state, esc_check.value.get('paused'), esc_check.value.get('paused_reason')),
                         ('native_queued', True, 'cancel'))
        agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id}, env=env1)
        self.assertIsNone(read(agent_dir / 'runtime.json').get('queue_state'))
        self.assertEqual(post_invocation(agent_dir, conv_id, env1), inject('esc without stop'))
        agy_bridge.handle_hook('Stop', {'conversationId': conv_id, 'fullyIdle': True}, env=env1)

        # 1b. One idle statusLine, then silence past the grace period: a new idle send reaps turn_active from
        #     runtime.json before resuming, so neither it nor the head stays paused; it queues behind the FIFO head
        #     and wakes the session for the head.
        agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id}, env=env1)
        m_silent_head, m_silent_tail = str(uuid4()), str(uuid4())
        _queue(launch1, m_silent_head, 'silent head')
        agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'idle'}, env=env1)
        doc = read(qpath1)
        doc['turn_active_at'] = '2020-01-01T00:00:00+00:00'
        agy_bridge._write_private_json(qpath1, doc)
        write(agent_dir / 'runtime.json', {
            **read(agent_dir / 'runtime.json'),
            'status': 'idle',
            'status_changed_at': '2020-01-01T00:00:01+00:00',
            'observed_at': '2020-01-01T00:00:01+00:00',
        })
        live_session1 = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        tail_res = adapter.send(live_session1, Message(m_silent_tail, 'silent tail', delivery='follow-up'), Mock())
        self.assertEqual((tail_res.state, tail_res.value['route'], tail_res.value.get('queued')),
                         ('native_queued', 'hook-user-input', True))
        _wait_state(launch1, m_silent_head, 'wake_pending')
        _wait_pings(1)
        self.assertEqual(agy_bridge.followup_status(agent_dir, launch1, m_silent_tail), ('queued', None))
        _wake(env1, 'silent head')
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch1, m_silent_head), 'handed_off')
        self.assertEqual(post_invocation(agent_dir, conv_id, env1), inject('silent tail'))
        agy_bridge.handle_hook('Stop', {'conversationId': conv_id, 'fullyIdle': True}, env=env1)

        # 2. Stop with fullyIdle=False (background work still running) ends the turn without pausing: a message
        #    queued after the last PostInvocation wakes the session at once. Then a crashed final Stop leaves
        #    unbroken idle, which pauses the next message as cancel instead of waking for it.
        agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id, 'invocationNum': 0}, env=env1)
        m_bg, m_crash_hook = str(uuid4()), str(uuid4())
        _queue(launch1, m_bg, 'after background turn')
        with patch.object(agy_bridge, '_spawn_idle_flush', return_value=True) as spawn_mock:
            self.assertEqual(agy_bridge.handle_hook('Stop', {'conversationId': conv_id, 'fullyIdle': False}, env=env1), {})
        spawn_mock.assert_called_once()
        self.assertEqual(agy_bridge.followup_status(agent_dir, launch1, m_bg), ('queued', None))
        agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'idle'}, env=env1)
        _wait_state(launch1, m_bg, 'wake_pending')
        _wait_pings(2)
        _wake(env1, 'after background turn')
        _queue(launch1, m_crash_hook, 'after hook crash')
        with patch.object(agy_bridge, 'handle_hook', side_effect=RuntimeError('hook crash')), \
                patch('sys.stdin') as fake_stdin:
            fake_stdin.read.return_value = json.dumps({'conversationId': conv_id, 'fullyIdle': True})
            self.assertEqual(agy_bridge.main(['hook', 'Stop']), 0)
        for _ in range(3):
            agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'idle'}, env=env1)
        time.sleep(0.1)
        self.assertEqual(agy_bridge.followup_status(agent_dir, launch1, m_crash_hook), ('queued', 'cancel'))
        _wait_pings(2)
        # A new idle follow-up resumes the paused FIFO head first and stays queued behind it.
        m_resume_tail = str(uuid4())
        live_after_crash = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        adapter.send(live_after_crash, Message(m_resume_tail, 'resume after crash', delivery='follow-up'), Mock())
        _wait_state(launch1, m_crash_hook, 'wake_pending')
        _wait_pings(3)
        _wake(env1, 'after hook crash')
        self.assertEqual(post_invocation(agent_dir, conv_id, env1), inject('resume after crash'))
        agy_bridge.handle_hook('Stop', {'conversationId': conv_id, 'fullyIdle': True}, env=env1)

        # 3. Stale claims from a crashed waker: (a) a stale wake_pending returns to queued (only the ping ever left)
        #    and is woken again; (b) legacy agentapi_submitting claims from the old bridge: a stop-hook receipt
        #    means no send began, so it re-queues; an agentapi receipt may have sent its text, so it is handed off
        #    and never resent, and the entry behind it still goes out.
        m_stale = str(uuid4())
        _queue(launch1, m_stale, 'stale wake')
        doc = read(qpath1)
        for item in doc['entries']:
            if item['id'] == m_stale:
                item.update(state='wake_pending', claimed_at='2020-01-01T00:00:00+00:00', claim_token='crashed')
        agy_bridge._write_private_json(qpath1, doc)
        agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'idle'}, env=env1)
        _wait_pings(4)
        _wake(env1, 'stale wake')
        agy_bridge.handle_hook('Stop', {'conversationId': conv_id, 'fullyIdle': True}, env=env1)

        agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'working'}, env=env1)
        m_pre_crash, m_mid_crash, m_behind = str(uuid4()), str(uuid4()), str(uuid4())
        _queue(launch1, m_pre_crash, 'pre-io crash', route='stop-hook')
        _queue(launch1, m_mid_crash, 'mid-io crash', route='agentapi')
        _queue(launch1, m_behind, 'unblocked behind')
        doc = read(qpath1)
        for item in doc['entries']:
            if item['id'] in (m_pre_crash, m_mid_crash):
                item.update(state='agentapi_submitting', claimed_at='2020-01-01T00:00:00+00:00')
        agy_bridge._write_private_json(qpath1, doc)
        agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'idle'}, env=env1)
        _wait_state(launch1, m_pre_crash, 'wake_pending')
        _wait_pings(5)
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch1, m_mid_crash), 'handed_off')
        _wake(env1, 'pre-io crash')
        self.assertEqual(post_invocation(agent_dir, conv_id, env1), inject('unblocked behind'))
        agy_bridge.handle_hook('Stop', {'conversationId': conv_id, 'fullyIdle': True}, env=env1)

        # 4. Agent killed mid-turn (with queued and wake_pending entries): both report failed and retryable.
        m_kill_q, m_kill_sub = str(uuid4()), str(uuid4())
        for mid, body in ((m_kill_q, 'killed queued'), (m_kill_sub, 'killed waking')):
            _queue(launch1, mid, body)
        doc = read(qpath1)
        doc['turn_active'] = True
        doc['turn_active_at'] = now()
        for item in doc['entries']:
            if item['id'] == m_kill_sub:
                item.update(state='wake_pending', claimed_at=now(), claim_token='killed')
        agy_bridge._write_private_json(qpath1, doc)
        write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'state': 'stopped'})
        stopped_session = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        for mid in (m_kill_q, m_kill_sub):
            res = adapter.get_delivery(stopped_session, mid)
            self.assertEqual(res.state, 'error', mid)
            self.assertTrue(res.value.get('definite_failure'), mid)

        # 5. Resume on a new launch: the old launch's sticky turn_active and claims never block it; an idle
        #    follow-up there sends one wake ping (never its text) while old-launch items stay retryable.
        launch_files.write_request(agent_dir, launch2, {'expected_native_id': conv_id, 'argv': [str(fake_agy)]})
        write(agent_dir / 'runtime.json', {
            'launch_id': launch2, 'state': 'running', 'status': 'idle', 'started_at': now(),
            'control_endpoint': {'transport': 'unix-json', 'address': str(self.work / 'rpc.sock')},
            'native_mode': {'policy': 'auto', 'mode': 'bridge', 'fallback_reason': None, 'bridge': BRIDGE},
            'native_bridge': BRIDGE,
        })
        agy_bridge.write_ls_info(agent_dir, launch2, server.address, 'tok-class-2', conv_id)
        env2 = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch2}
        qpath2 = agent_dir / 'launches' / launch2 / agy_bridge.FOLLOWUPS_FILE
        resumed_session = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        recipient_ok = json.dumps({'response': {'sendMessage': {'recipientId': conv_id}}})
        send_exec = Mock()
        send_exec.command.return_value = subprocess.CompletedProcess([str(fake_agy)], 0, recipient_ok, '')
        m_resumed = str(uuid4())
        sent_resumed = adapter.send(resumed_session, Message(m_resumed, 'resumed follow-up', delivery='follow-up'), send_exec)
        self.assertEqual((sent_resumed.state, sent_resumed.value['route']), ('native_queued', 'hook-user-input'))
        send_exec.command.assert_called_once()
        self.assertEqual(send_exec.command.call_args[0][0].argv[-2:], (conv_id, agy_bridge.WAKE_PING))
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch2, m_resumed), 'wake_pending')
        for mid in (m_kill_q, m_kill_sub):
            res = adapter.get_delivery(resumed_session, mid)
            self.assertEqual(res.state, 'error', mid)
            self.assertTrue(res.value.get('definite_failure'), mid)
        _wake(env2, 'resumed follow-up')
        agy_bridge.handle_hook('Stop', {'conversationId': conv_id, 'fullyIdle': True}, env=env2)
        agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'idle'}, env=env2)

        # 6. A waker that stalls past the claim timeout: the reaper re-queues its claim and a later wake
        #    re-claims it; the stalled sender's late success changes nothing and the text is injected once.
        m_stall = str(uuid4())

        def _stalled_send(command, timeout=None):
            doc2 = read(qpath2)
            for item in doc2['entries']:
                if item['id'] == m_stall:
                    item['claimed_at'] = '2020-01-01T00:00:00+00:00'
            agy_bridge._write_private_json(qpath2, doc2)
            self.assertTrue(agy_bridge._flush_idle_followup(agent_dir, launch2, read(agent_dir / 'properties.json'), conv_id))
            return subprocess.CompletedProcess([str(fake_agy)], 0, recipient_ok, '')

        stall_exec = Mock()
        stall_exec.command.side_effect = _stalled_send
        stall_res = adapter.send(resumed_session, Message(m_stall, 'stalled wake', delivery='follow-up'), stall_exec)
        self.assertEqual(stall_res.state, 'native_queued')
        _wait_pings(6)
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch2, m_stall), 'wake_pending')
        _wake(env2, 'stalled wake')
        self.assertEqual(post_invocation(agent_dir, conv_id, env2), {})
        agy_bridge.handle_hook('Stop', {'conversationId': conv_id, 'fullyIdle': True}, env=env2)

        # 7. Stop with terminationReason=ERROR pauses queued messages, records runtime.json queue_state,
        #    reports paused=True + paused_reason='error' on deliver --check (never restarted by deliver --retry),
        #    resists idle statusLine renders, and resumes FIFO when a new mv2 follow-up arrives while idle.
        from multiverse.tools import deliver as deliver_tool
        from multiverse.universe.mailbox import append_message, update_message
        agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id}, env=env2)
        err_msg = append_message(agent_dir, 'after error', {'name': 'user'}, 'follow-up', target_session=conv_id)
        m_err = err_msg['id']
        _queue(launch2, m_err, 'after error')
        update_message(agent_dir, m_err, submission_state='accepted', delivery_method='native', attempts=[{
            'state': 'native_queued', 'mode': 'follow-up', 'message_id': m_err,
            'native_session_id': conv_id, 'launch_id': launch2, 'at': now(),
        }])
        self.assertEqual(
            agy_bridge.handle_hook(
                'Stop', {'conversationId': conv_id, 'fullyIdle': True, 'terminationReason': 'ERROR'}, env=env2,
            ),
            {},
        )
        qs_err = read(agent_dir / 'runtime.json').get('queue_state')
        self.assertEqual(qs_err, {
            'native_session_id': conv_id, 'launch_id': launch2,
            'state': 'paused', 'reason': 'error', 'paused_count': 1,
            'paused_message_ids': [m_err],
        })
        self.assertNotIn(m_stall, qs_err['paused_message_ids'])
        err_deliv = adapter.get_delivery(resumed_session, m_err)
        self.assertEqual(err_deliv.state, 'native_queued')
        self.assertTrue(err_deliv.value.get('paused'))
        self.assertEqual(err_deliv.value.get('paused_reason'), 'error')
        with patch.object(native, 'send_or_wake', side_effect=AssertionError('retry must not restart paused queue')):
            retried_paused = deliver_tool.run(self.root, agent=agent_id, retry=True)
        self.assertEqual(retried_paused['messages'], [])
        for _ in range(4):
            agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'idle'}, env=env2)
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch2, m_err), 'queued')
        _wait_pings(6)
        m_err_new = str(uuid4())
        idle_session2 = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        new_fu_res = adapter.send(idle_session2, Message(m_err_new, 'resume via followup', delivery='follow-up'), Mock())
        self.assertEqual((new_fu_res.state, new_fu_res.value['route']), ('native_queued', 'hook-user-input'))
        self.assertTrue(new_fu_res.value.get('queued'))
        self.assertIsNone(read(agent_dir / 'runtime.json').get('queue_state'))
        _wait_state(launch2, m_err, 'wake_pending')
        _wait_pings(7)
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch2, m_err_new), 'queued')
        _wake(env2, 'after error')
        self.assertEqual(post_invocation(agent_dir, conv_id, env2), inject('resume via followup'))
        agy_bridge.handle_hook('Stop', {'conversationId': conv_id, 'fullyIdle': True}, env=env2)

        # 8. USER_CANCELED pause stamps queue_state with reason='cancel', clears on the next PreInvocation,
        #    and a stale paused queue_state copied onto a new launch clears at SessionStart.
        agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id}, env=env2)
        m_cancel = str(uuid4())
        _queue(launch2, m_cancel, 'after cancel')
        self.assertEqual(
            agy_bridge.handle_hook(
                'Stop', {'conversationId': conv_id, 'fullyIdle': True, 'terminationReason': 'USER_CANCELED'}, env=env2,
            ),
            {},
        )
        self.assertEqual(read(agent_dir / 'runtime.json').get('queue_state'), {
            'native_session_id': conv_id, 'launch_id': launch2,
            'state': 'paused', 'reason': 'cancel', 'paused_count': 1,
            'paused_message_ids': [m_cancel],
        })
        self.assertNotIn(m_err, read(agent_dir / 'runtime.json')['queue_state']['paused_message_ids'])
        self.assertNotIn(m_err_new, read(agent_dir / 'runtime.json')['queue_state']['paused_message_ids'])
        cancel_deliv = adapter.get_delivery(idle_session2, m_cancel)
        self.assertEqual((cancel_deliv.value.get('paused'), cancel_deliv.value.get('paused_reason')), (True, 'cancel'))
        agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id}, env=env2)
        self.assertIsNone(read(agent_dir / 'runtime.json').get('queue_state'))
        self.assertEqual(post_invocation(agent_dir, conv_id, env2), inject('after cancel'))
        # New launch SessionStart clears stale queue_state carried over from an earlier launch.
        launch3 = str(uuid4())
        (agent_dir / 'launches' / launch3).mkdir(parents=True)
        write(agent_dir / 'runtime.json', {
            **read(agent_dir / 'runtime.json'),
            'launch_id': launch3,
            'queue_state': {'native_session_id': conv_id, 'launch_id': launch2, 'state': 'paused', 'reason': 'error', 'paused_count': 1},
        })
        env3 = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch3}
        agy_bridge.handle_hook('SessionStart', {'conversationId': conv_id}, env=env3)
        self.assertIsNone(read(agent_dir / 'runtime.json').get('queue_state'))
        # Stale same-launch callback for an old conversation cannot clear or overwrite the newly bound pause.
        stale_old_conv = str(uuid4())
        live_pause = {
            'native_session_id': conv_id, 'launch_id': launch3,
            'state': 'paused', 'reason': 'error', 'paused_count': 1,
        }
        for stale_entries in ([], [{'native_id': stale_old_conv, 'paused': True, 'paused_reason': 'cancel'}]):
            write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'queue_state': live_pause})
            agy_bridge._sync_runtime_queue_state_locked(agent_dir, launch3, stale_old_conv, stale_entries)
            self.assertEqual(read(agent_dir / 'runtime.json').get('queue_state'), live_pause)

    def test_hook_injection_steers_turn_endings_human_race_and_receipts(self):
        """Hooks must deliver each mv2 message as a real user message at the right point: a busy steer before the
        next model call, a follow-up only after a turn-ending response (steers first), a wake never taking over a
        turn the person typed, and receipts confirmed only by hook-injected rows; a break silently delays, reorders
        or misreports messages."""
        server = _LoopbackListener()
        self.addCleanup(server.close)
        agent_id, launch_id, conv_id = str(uuid4()), str(uuid4()), str(uuid4())
        home = self._create_saved_conversation(conv_id)
        agent_dir = self.root / 'state' / 'agents' / agent_id
        (agent_dir / 'launches' / launch_id).mkdir(parents=True)
        fake_agy = self.work / 'fake-agy-inject'
        fake_agy.write_text(f'#!{sys.executable}\nimport json, sys\n'
                            'print(json.dumps({"response": {"sendMessage": {"recipientId": sys.argv[3]}}}))\n')
        fake_agy.chmod(0o755)
        launch_files.write_request(agent_dir, launch_id, {'expected_native_id': None, 'argv': [str(fake_agy)]})
        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'injected', 'harness': 'agy', 'workspace': str(self.work),
            'universe_id': read(self.root / 'universe.json')['id'],
            'native_session_provider': 'agy', 'native_session_id': conv_id,
            'native_session_home': os.path.realpath(home),
        })
        write(agent_dir / 'runtime.json', {
            'launch_id': launch_id, 'state': 'running', 'status': 'working', 'started_at': now(),
            'control_endpoint': {'transport': 'unix-json', 'address': str(self.work / 'rpc.sock')},
            'native_mode': {'policy': 'auto', 'mode': 'bridge', 'fallback_reason': None, 'bridge': BRIDGE},
            'native_bridge': BRIDGE,
        })
        agy_bridge.write_ls_info(agent_dir, launch_id, server.address, 'tok-inject', conv_id)
        env = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch_id}
        adapter = AgyAdapter.configured('agy', {'executable': str(fake_agy)})
        log = Path(os.path.realpath(home)) / 'brain' / conv_id / '.system_generated' / 'logs' / 'transcript.jsonl'

        def session():
            return SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)

        def send(text, delivery):
            mid = str(uuid4())
            idle_exec = Mock()
            res = adapter.send(session(), Message(mid, text, delivery=delivery), idle_exec)
            self.assertEqual((res.state, res.value['route'], res.value.get('queued')), ('native_queued', 'hook-user-input', True))
            idle_exec.command.assert_not_called()
            return mid

        def append(source, text):
            _POST_STEP[0] += 1
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open('a') as handle:
                handle.write(json.dumps({'step_index': _POST_STEP[0], 'source': source, 'type': 'USER_INPUT',
                                         'status': 'DONE', 'created_at': now(),
                                         'content': f'<USER_REQUEST>\n{text}\n</USER_REQUEST>'}) + '\n')
            return _POST_STEP[0]

        def pre(num, **extra):
            return agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id, 'invocationNum': num, **extra}, env=env)

        # 1. A busy steer waits through a tool step's PostInvocation and goes in before the next model call, but
        #    never once mv2 kill has started, even when the kill lands after the hook's entry check.
        pre(0)
        m_steer = send('steer now', 'steer')
        self.assertEqual(post_invocation(agent_dir, conv_id, env, tool_calls=True), {})
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_steer), 'queued')
        load = agy_bridge._load_followups_record_locked

        def kill_lands(path):
            write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'ending_at': now()})
            return load(path)

        with patch.object(agy_bridge, '_load_followups_record_locked', side_effect=kill_lands):
            self.assertEqual(pre(1), {})
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_steer), 'queued')
        write(agent_dir / 'runtime.json', {k: v for k, v in read(agent_dir / 'runtime.json').items() if k != 'ending_at'})
        self.assertEqual(pre(1), user_message('steer now'))
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_steer), 'handed_off')

        # 2. A busy follow-up never goes in on a tool step or an unfinished response; on the turn-ending step a
        #    steer that arrived meanwhile goes first, a repeated PostInvocation for that step pops nothing, and the
        #    follow-up goes in on the next turn-ending step.
        m_follow = send('after turn', 'follow-up')
        self.assertEqual(post_invocation(agent_dir, conv_id, env, tool_calls=True), {})
        self.assertEqual(post_invocation(agent_dir, conv_id, env, status='RUNNING'), {})
        send('late steer', 'steer')
        self.assertEqual(post_invocation(agent_dir, conv_id, env), inject('late steer'))
        self.assertEqual(agy_bridge.handle_hook('PostInvocation', {'conversationId': conv_id}, env=env), {})
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_follow), 'queued')
        pre(2)
        self.assertEqual(post_invocation(agent_dir, conv_id, env), inject('after turn'))
        pre(3)
        self.assertEqual(post_invocation(agent_dir, conv_id, env), {})
        # PostInvocation's initialNumSteps: an earlier step's reply never counts as this invocation's turn end.
        m_early = send('not mid-turn', 'follow-up')
        self.assertEqual(agy_bridge.handle_hook(
            'PostInvocation', {'conversationId': conv_id, 'initialNumSteps': _POST_STEP[0] + 1}, env=env), {})
        self.assertEqual(post_invocation(agent_dir, conv_id, env, initialNumSteps=_POST_STEP[0] + 1), inject('not mid-turn'))
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_early), 'handed_off')

        # 3. Receipts: a hook-injected (SYSTEM_SDK) row confirms the message; a typed row with the same text
        #    (USER_EXPLICIT) never does, and the wake ping is never read as an mv2 message.
        append('SYSTEM_SDK', 'steer now')
        self.assertTrue(adapter.get_delivery(session(), m_steer).value['transcript_confirmed'])
        m_typed = send('typed text', 'follow-up')
        append('USER_EXPLICIT', 'typed text')
        typed_check = adapter.get_delivery(session(), m_typed)
        self.assertEqual((typed_check.value['transcript_confirmed'], typed_check.value.get('queued')), (False, True))
        ping = {'step_index': 0, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE', 'created_at': now(),
                'content': f'<SYSTEM_MESSAGE>\n[Message] timestamp={now()} sender=system '
                           f'priority=MESSAGE_PRIORITY_HIGH content={agy_bridge.WAKE_PING}\n</SYSTEM_MESSAGE>'}
        self.assertEqual(agy_storage._extracted_candidates(ping, route='agentapi'), ())
        _POST_STEP[0] += 1
        with log.open('a') as handle:
            handle.write(json.dumps({**ping, 'step_index': _POST_STEP[0]}) + '\n')
        rows = {row.ref: row.label for row in adapter.transcript_view(session()).rows}
        self.assertEqual(rows[f'step-{_POST_STEP[0]}'], 'injected')

        # 4. A person types while a wake for a follow-up is in flight: the typed turn runs first and the follow-up
        #    goes back to the queue (to go in when that turn ends); a steer in the same race still goes in.
        #    Stop kicks a wake for the follow-up still queued; the test claims that wake itself, so no detached
        #    helper may run here (one claims it first whenever the test process is descheduled).
        with patch.object(agy_bridge, '_spawn_idle_flush', return_value=True) as kick:
            agy_bridge.handle_hook('Stop', {'conversationId': conv_id, 'fullyIdle': True}, env=env)
            self.assertEqual(kick.call_count, 1)
            agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'idle'}, env=env)
        self.assertEqual(agy_bridge.claim_if_idle_head(agent_dir, launch_id, m_typed, conv_id), 'claimed')
        # The typed prompt is longer than the hooks' 64 KB transcript tail, which must still find it.
        typed_step = append('USER_EXPLICIT', 'a person typed this ' + 'x' * (70 << 10))

        def typed_turn(*joined):
            # The person's turn: never attributed to the woken mv2 message, anchored at the typed row (init:);
            # a woken steer that still goes in joins it.
            edges, injected = agy_bridge._on_turn_start(
                agent_dir, launch_id, conv_id, invocation_num=0, initial_num_steps=typed_step + 1, env=env,
            )
            self.assertEqual([(type(edge).__name__, edge.source, edge.attempt, edge.turn.split(':')[0]) for edge in edges],
                             [('TurnStarted', 'person', None, 'init'),
                              *(('TurnJoined', 'harness', mid, 'init') for mid in joined)])
            return injected

        self.assertEqual(typed_turn(), [])
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_typed), 'queued')
        self.assertEqual(post_invocation(agent_dir, conv_id, env), inject('typed text'))
        # A Stop before that continuation's PreInvocation leaves no stale attempt to steal the next typed turn.
        agy_bridge.handle_hook('Stop', {'conversationId': conv_id, 'fullyIdle': True}, env=env)
        with patch.object(agy_bridge, '_spawn_idle_flush', return_value=True):
            agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'idle'}, env=env)
        m_race_steer, wake_exec = str(uuid4()), Mock()
        wake_exec.command.return_value = subprocess.CompletedProcess(
            ['agy'], 0, json.dumps({'response': {'sendMessage': {'recipientId': conv_id}}}), '',
        )
        adapter.send(session(), Message(m_race_steer, 'race steer', delivery='steer'), wake_exec)
        self.assertEqual(wake_exec.command.call_args[0][0].argv[-1], agy_bridge.WAKE_PING)
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_race_steer), 'wake_pending')
        typed_step = append('USER_EXPLICIT', 'typed again')
        self.assertEqual(typed_turn(m_race_steer), ['race steer'])

        # 5. A launch an older mv2 made (agy-bridge-v1, no bridge in native_mode: no PostInvocation hook, maybe an
        #    agy that ignores injectSteps) is never upgraded by these hooks, never gets text, and says to restart.
        write(agent_dir / 'runtime.json', {
            **read(agent_dir / 'runtime.json'), 'native_bridge': 'agy-bridge-v1',
            'native_mode': {'policy': 'auto', 'mode': 'bridge', 'fallback_reason': None},
        })
        m_old, m_old_follow = str(uuid4()), str(uuid4())
        agy_bridge.enqueue_message(agent_dir, launch_id, m_old, conv_id, 'queued before the update', mode='steer')
        agy_bridge.write_receipt(agent_dir, m_old_follow, launch_id=launch_id, native_id=conv_id, route='stop-hook',
                                 submitted_at=now(), text_sha256=agy_storage.message_hash('old follow-up'))
        agy_bridge.enqueue_message(agent_dir, launch_id, m_old_follow, conv_id, 'old follow-up')
        self.assertEqual(adapter.connection_problem(session()), RestartRequired(agy.OLDER_BRIDGE))
        self.assertEqual(pre(1), {})
        self.assertEqual(post_invocation(agent_dir, conv_id, env), {})
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_old), 'queued')
        self.assertEqual(read(agent_dir / 'runtime.json')['native_bridge'], 'agy-bridge-v1')
        # Nor does its agent's next mv2 command (the shell callback) record the new bridge for it.
        self.assertIsNone(adapter.shell_callback(session(), {
            'ANTIGRAVITY_LS_ADDRESS': server.address, 'ANTIGRAVITY_CSRF_TOKEN': 'tok-new',
            'ANTIGRAVITY_CONVERSATION_ID': conv_id,
        }))
        old_send = adapter.send(session(), Message(str(uuid4()), 'after the update', delivery='steer'), Mock())
        self.assertEqual((old_send.state, old_send.reason), ('unavailable', agy.OLDER_BRIDGE))
        # The exact lines for this running agent: the cause once, then core's kill-then-resume advice once.
        cause = "This launch's Antigravity bridge predates hook-injected user messages"
        refused = (f'Not delivered to injected: {cause}. Saved; restart it with mv2 kill injected, then mv2 resume injected, '
                   'then mv2 deliver injected --retry or --dismiss.')
        for options in ({}, {'retry': True}):  # send and deliver --retry
            self.assertEqual(_messaging.delivery_line('injected', old_send.to_dict(), delivery='steer', running=True,
                                                      **options), refused)
        self.assertEqual(
            _messaging.delivery_line('injected', old_send.to_dict(), delivery='steer', running=True, check=True),
            f'injected: could not check delivery: {cause}. Saved. Restart it with mv2 kill injected, then mv2 resume '
            'injected. Then run mv2 deliver injected --check.',
        )
        # Its queued follow-up can't go in any more: it waits for the restart (not "queued for its next turn"),
        # and once that launch ends it settles as failed so --retry resends it.
        stranded = adapter.get_delivery(session(), m_old_follow)
        self.assertEqual((stranded.state, stranded.reason, stranded.value.get('restart_required')),
                         ('pending', agy.OLDER_BRIDGE, True))
        write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'state': 'stopped'})
        settled = adapter.get_delivery(session(), m_old_follow)
        self.assertEqual((settled.state, settled.value.get('definite_failure')), ('error', True))

    def test_model_catalog_launch_effort_and_display_names(self):
        """Antigravity's offline model table, --effort argv placement, suffixed transcript splitting and Silicon23
        short display names keep the dashboard from showing raw IDs like gemini-4-neon-xhigh and reject invalid
        or conflicting efforts before launching."""
        from multiverse import display
        from multiverse.runtime import model_choices
        from multiverse.universe import templates

        adapter = AgyAdapter.configured('agy', {})
        self.assertTrue(adapter.supports_launch_effort)
        catalog = adapter.models(environment={})
        self.assertEqual(catalog.source, 'table')
        self.assertTrue(catalog.free_form)
        by_id = {item.id: item for item in catalog.models}
        self.assertEqual(by_id['gemini-4-neon'].name, 'Gemini Neon')
        self.assertEqual(by_id['gemini-4-neon'].efforts, ('low', 'medium', 'high', 'xhigh'))
        self.assertEqual(by_id['gemini-4-carbon'].name, 'Gemini Carbon')
        self.assertEqual(by_id['gemini-4-hydrogen'].name, 'Gemini Hydrogen')
        self.assertEqual(by_id['gemini-helium'].name, 'Gemini Helium')
        self.assertEqual(by_id['gemini-helium'].efforts, ('low', 'medium', 'high', 'xhigh'))
        self.assertEqual(by_id['gemini-3.8-flash'].name, 'Gemini 3.8 Flash')
        self.assertEqual(by_id['gemini-3.8-flash'].efforts, ('low', 'medium', 'high'))
        self.assertEqual(by_id['gemini-pro-orchestrator-neon'].efforts, ())

        # Base IDs validate efforts; suffixed IDs stay usable unrestricted without --effort but reject conflicts.
        self.assertTrue(adapter.check_model('gemini-4-neon', effort='xhigh', environment={}).ok)
        self.assertTrue(adapter.check_model('gemini-4-neon', effort='xhigh', environment={}).verified)
        self.assertFalse(adapter.check_model('gemini-4-neon', effort='max', environment={}).ok)
        self.assertFalse(adapter.check_model('gemini-pro-orchestrator-neon', effort='low', environment={}).ok)
        suffixed_ok = adapter.check_model('gemini-4-neon-xhigh', environment={})
        self.assertTrue(suffixed_ok.ok)
        self.assertFalse(suffixed_ok.verified)
        self.assertEqual(suffixed_ok.effort, 'xhigh')
        self.assertFalse(adapter.check_model('gemini-4-neon-xhigh', effort='low', environment={}).ok)
        self.assertFalse(adapter.check_model('gemini-4-neon-xhigh', effort='xhigh', environment={}).ok)
        unknown = adapter.check_model('gemini-future-preview', effort='high', environment={})
        self.assertTrue(unknown.ok)
        self.assertFalse(unknown.verified)

        # Spawn and resume place single-token --effort=LEVEL before --prompt-interactive=... in both bridge and plain modes,
        # so an unchecked effort starting with '-' on an unlisted model can never be parsed as another CLI flag.
        conv_resume = str(uuid4())
        home_resume = self._create_saved_conversation(conv_resume)
        resume_session = SessionHandle('a1', 'agy', str(self.work), 'l1', conv_resume, home=os.path.realpath(home_resume))
        for bridge_flag in (True, False):
            configured = AgyAdapter.configured('agy', {'inbox_bridge': bridge_flag})
            values = self._values(task='do task')
            cmd = configured.spawn(LaunchContext('spawn', values, 'gemini-4-neon', {'HOME': str(self.work)}, effort='xhigh'))
            self.assertEqual(cmd.argv[-1], '--prompt-interactive=do task')
            idx = cmd.argv.index('--effort=xhigh')
            self.assertLess(idx, len(cmd.argv) - 1)
            rcmd = configured.resume(
                resume_session,
                LaunchContext('resume', self._values(task='wake now'), 'gemini-4-neon', {'HOME': str(self.work)},
                              resume_prompt='wake now', effort='high'),
            )
            self.assertEqual(rcmd.argv[-1], '--prompt-interactive=wake now')
            ridx = rcmd.argv.index('--effort=high')
            self.assertLess(ridx, len(rcmd.argv) - 1)
        dash_cmd = AgyAdapter.configured('agy', {}).spawn(
            LaunchContext('spawn', self._values(task='hi'), 'gemini-future-preview', {'HOME': str(self.work)}, effort='-weird'),
        )
        self.assertIn('--effort=-weird', dash_cmd.argv)
        self.assertNotIn('-weird', dash_cmd.argv)
        # 1.6.6 checked version, the subscription models checked on 1.6.6 (including gemini-helium), and earlier models.
        defaults = read(AgyAdapter.package / 'defaults.json')
        self.assertEqual(defaults['checked_cli_version'], '1.6.6')
        self.assertEqual(catalog.version, defaults['checked_cli_version'])
        # 1.5.30 added `none` to --effort: known catalog models stay strict, while raw args and account listing accept `none`.
        self.assertFalse(adapter.check_model('gemini-4-neon', effort='none', environment={}).ok)
        self.assertTrue(adapter.check_model('gemini-future-preview', effort='none', environment={}).ok)
        none_cmd = AgyAdapter.configured('agy', {'args': ['--effort', 'none']}).spawn(
            LaunchContext('spawn', self._values(task='hi'), 'gemini-future-preview', {'HOME': str(self.work)}),
        )
        self.assertIn('--effort=none', none_cmd.argv)
        self.assertEqual(agy._listed_efforts('gemini-future-preview', ('gemini-future-preview-none',)), ['none'])
        self.assertIsNone(agy.account_model_problem('gemini-future-preview', 'none', ('gemini-future-preview-none',)))
        self.assertIn(
            'at effort none, not high',
            agy.account_model_problem('gemini-future-preview', 'high', ('gemini-future-preview-none',)),
        )
        self.assertEqual((by_id['claude-sonnet-4-6'].efforts, by_id['claude-opus-4-6-thinking'].efforts), ((), ()))
        self.assertIn('gemini-4-carbon', by_id)
        self.assertIn('gemini-pro-orchestrator', by_id)
        self.assertIn('gemini-pro-orchestrator-argon', by_id)

        # Running transcript with suffixed model splits into (model, effort) so base shows "Gemini Neon (xhigh)"
        # and Silicon23 shows "Neon (xhigh)".
        for template_name, expected_label in (('base', 'Gemini Neon (xhigh)'), ('Silicon23', 'Neon (xhigh)')):
            with self.subTest(template=template_name):
                scope = templates.create(self.work / f'tpl-{template_name}', template_name, template_name, self.work)
                conv_id = str(uuid4())
                home = self._create_saved_conversation(conv_id)
                transcript = home / 'brain' / conv_id / '.system_generated' / 'logs' / 'transcript.jsonl'
                transcript.parent.mkdir(parents=True, exist_ok=True)
                transcript.write_text(
                    json.dumps({'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                                'input_tokens': 100, 'output_tokens': 20, 'created_at': now()}) + '\n'
                )
                measured, _ = agy_storage.measured_usage(conv_id, home)
                self.assertEqual((measured.model, measured.effort), ('gemini-4-neon', 'xhigh'))
                row = {
                    'harness': 'agy', 'live': 'alive',
                    'model': 'gemini-4-neon-xhigh', 'effort': None,
                    'model_name': model_choices.model_name(scope, {'harness': 'agy'}, 'gemini-4-neon-xhigh', {}),
                    'observed_model_name': model_choices.model_name(scope, {'harness': 'agy'}, measured.model, {}),
                    'usage': {'state': 'ok', 'value': {'model': measured.model, 'effort': measured.effort}},
                }
                self.assertEqual(display.model_label(row), expected_label)

    def test_launch_refuses_a_model_the_account_does_not_list(self):
        """Antigravity silently runs its default model for one the account can't use, spending a model nobody chose,
        so a launch checks `agy models` first; fragile because plans differ, a wrong refusal blocks every launch, and
        an uncached listing adds about 2 s to each launch in a batch."""
        import multiverse.harnesses.agy as agy_module
        listing = ('gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\ngemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)\n'
                   'claude-sonnet-4-6\tClaude Sonnet 4.6 (Thinking)\n')
        listing_file = self.work / 'agy-models-listing.txt'
        listing_file.write_text(listing)
        fake = self.work / 'agy-models-stub'
        calls = self.work / 'agy-models-calls.txt'
        calls.write_text('')
        fake.write_text(
            f'#!{sys.executable}\nimport sys\nfrom pathlib import Path\n'
            'if sys.argv[1:] == ["--version"]:\n    print("agy 1.5.18"); sys.exit(0)\n'
            'if sys.argv[1:] == ["models"]:\n'
            f'    Path({str(calls)!r}).open("a").write("models\\n")\n'
            f'    if Path({str(self.work / "models-fail")!r}).exists(): print("gemini-4-hydrogen-high\\tpartial"); sys.exit(1)\n'
            f'    print(Path({str(listing_file)!r}).read_text(), end=""); sys.exit(0)\n'
        )
        fake.chmod(0o755)
        home = self.work / 'agy-home'
        agy_root = home / '.gemini' / 'antigravity-cli'
        agy_root.mkdir(parents=True)
        (agy_root / 'installation_id').write_text('')  # agy has run here; no sign-in file, as with the keychain
        adapter = AgyAdapter.configured('agy', {'executable': str(fake)})
        environment = {'HOME': str(home), 'PATH': os.environ['PATH']}

        def spawn(model, effort=None):
            return adapter.spawn(LaunchContext('spawn', self._values(task='hi'), model, environment, effort=effort))

        argv = spawn('gemini-4-hydrogen', 'medium').argv
        self.assertEqual((argv[argv.index('--model') + 1], '--effort=medium' in argv), ('gemini-4-hydrogen', True))
        spawn('gemini-4-hydrogen')
        spawn('gemini-4-hydrogen-medium')
        spawn('claude-sonnet-4-6')
        for model, effort, why in (
                ('gemini-4-neon', None, 'Antigravity on this account has no model gemini-4-neon, so it would silently '
                                        'run its default model instead. This account lists: gemini-4-hydrogen '
                                        '(medium, high), claude-sonnet-4-6. Pick one with --model (and --effort).'),
                ('gemini-4-hydrogen', 'low', 'runs gemini-4-hydrogen at effort medium, high, not low'),
                ('claude-sonnet-4-6', 'low', 'runs claude-sonnet-4-6 without an effort')):
            with self.subTest(model=model, effort=effort):
                with self.assertRaises(LaunchRefused) as refused:
                    spawn(model, effort)
                self.assertIn(why, str(refused.exception))
        # All of those launches, in one process, listed the account once. When its plan changes, a process sees it
        # once its listing is older than ACCOUNT_MODELS_SECONDS, and a new process at once.
        self.assertEqual(calls.read_text().count('models'), 1)
        listing_file.write_text(listing + 'gemini-4-neon\tGemini 4 Neon\n')
        with self.assertRaises(LaunchRefused):
            spawn('gemini-4-neon')
        with patch.object(agy_module, 'ACCOUNT_MODELS_SECONDS', 0):
            spawn('gemini-4-neon')
        self.assertEqual(calls.read_text().count('models'), 2)
        listing_file.write_text(listing)
        agy_module._account_models.clear()
        # A resume or wake can't take --model: the fix names mv2 set-model. (It asks the host HOME's agy.)
        conv = str(uuid4())
        saved = self._create_saved_conversation(conv)
        (Path(saved) / 'installation_id').write_text('')
        with self.assertRaises(LaunchRefused) as refused:
            adapter.resume(SessionHandle('a1', 'agy', str(self.work), 'l1', conv, home=os.path.realpath(saved)),
                           LaunchContext('resume', self._values(task='wake'), 'gemini-4-neon', environment,
                                         resume_prompt='wake'))
        self.assertTrue(str(refused.exception).endswith(
            'Give it one with mv2 set-model builder --model MODEL (and --effort), then try again.'))
        # A model from customModels, or a listing that fails (as an agy that isn't signed in does), is never refused.
        (agy_root / 'settings.json').write_text(json.dumps({'customModels': [{'model_name': 'gemini-4-neon'}]}))
        spawn('gemini-4-neon')
        (agy_root / 'settings.json').unlink()
        (self.work / 'models-fail').write_text('')
        agy_module._account_models.clear()
        spawn('gemini-4-neon')
        # Where agy has never run (as in a fresh home), it isn't asked at all: listing also checks for updates.
        (agy_root / 'installation_id').unlink()
        before = calls.read_text().count('models')
        spawn('gemini-4-neon')
        self.assertEqual(calls.read_text().count('models'), before)

    def test_queued_prompts_and_live_pane_display(self):
        """Antigravity's Stop-hook queue feeds core's queued-prompts send guard without exposing text, failing closed
        to unknown coverage on damaged/wrong-launch/in-flight files, and display_pane strips only the composer."""
        from multiverse.runtime import queued_prompts
        from multiverse.tools import send as send_tool
        from multiverse.universe.mailbox import append_message, update_message

        agent_id, launch_id, conv1, conv2 = str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4())
        peer_id = str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        peer_dir = self.root / 'state' / 'agents' / peer_id
        launch_dir = agent_dir / 'launches' / launch_id
        launch_dir.mkdir(parents=True)
        peer_dir.mkdir(parents=True)
        home = self._create_saved_conversation(conv1)
        uni_id = read(self.root / 'universe.json')['id']
        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'worker', 'harness': 'agy', 'workspace': str(self.work),
            'universe_id': uni_id, 'native_session_provider': 'agy',
            'native_session_id': conv1, 'native_session_home': os.path.realpath(home),
        })
        write(agent_dir / 'runtime.json', {
            'launch_id': launch_id, 'state': 'running', 'status': 'working',
            'control_endpoint': {'transport': 'unix-json', 'address': str(self.work / 'rpc.sock')},
            'native_mode': {'policy': 'auto', 'mode': 'bridge', 'fallback_reason': None, 'bridge': BRIDGE},
            'native_bridge': BRIDGE,
        })
        write(peer_dir / 'properties.json', {
            'id': peer_id, 'name': 'peer', 'harness': 'agy', 'workspace': str(self.work),
            'universe_id': uni_id, 'native_session_provider': 'agy',
        })
        write(peer_dir / 'runtime.json', {'launch_id': str(uuid4()), 'state': 'dormant', 'status': 'unknown'})

        adapter = AgyAdapter.configured('agy', {})
        session = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)

        # Unbound launch (before native_bridge=BRIDGE) or plain launch reports unavailable; once hooks bind
        # native_bridge=BRIDGE, queued_prompts works even before agy-ls.json is written.
        unbound_session = SessionHandle.from_records(
            read(agent_dir / 'properties.json'),
            {**read(agent_dir / 'runtime.json'), 'native_bridge': None},
            agent_dir,
        )
        self.assertEqual(adapter.queued_prompts(unbound_session).state, 'unavailable')
        self.assertEqual(AgyAdapter.configured('agy', {'inbox_bridge': False}).queued_prompts(session).state, 'unavailable')
        self.assertEqual(adapter.queued_prompts(session).state, 'ok')

        agy_bridge.write_ls_info(agent_dir, launch_id, '127.0.0.1:4242', 'tok-q', conv1)
        self.assertEqual(adapter.capabilities(session)['queued'].state, 'supported')

        # Missing queue file -> complete with empty entries.
        empty = adapter.queued_prompts(session)
        self.assertEqual(empty.state, 'ok')
        self.assertEqual((empty.value['coverage'], empty.value['entries']), ('complete', []))

        # Enqueue a follow-up from peer, verify queued_prompts lists its ID without text and blocks peer reply without --force.
        msg = append_message(agent_dir, 'secret queued body', {'agent_id': peer_id, 'name': 'peer', 'universe': str(self.root)}, 'follow-up', target_session=conv1)
        update_message(agent_dir, msg['id'], submission_state='accepted', attempts=[{
            'launch_id': launch_id, 'native_session_id': conv1, 'message_id': msg['id'],
            'mode': 'follow-up', 'state': 'native_queued', 'value': {'route': 'stop-hook'},
        }])
        agy_bridge.enqueue_followup(agent_dir, launch_id, msg['id'], conv1, 'secret queued body')
        # Another conversation's entry (pre-/clear) is ignored.
        agy_bridge.enqueue_followup(agent_dir, launch_id, str(uuid4()), conv2, 'other conv')

        listed = adapter.queued_prompts(session)
        self.assertEqual(listed.state, 'ok')
        self.assertEqual(listed.value['coverage'], 'complete')
        self.assertEqual([e['message_id'] for e in listed.value['entries']], [msg['id']])
        self.assertNotIn('secret queued body', json.dumps(listed.value))

        with patch.object(native.NativeExecutor, 'check_session', return_value=None):
            report, senders, _ = queued_prompts.for_send(self.root, agent_id)
        self.assertEqual((report.state, report.coverage), ('ok', 'complete'))
        self.assertEqual([e.message_id for e in report.entries], [msg['id']])
        self.assertEqual(senders, frozenset({peer_id}))

        # In-flight agentapi_submitting downgrades coverage to unknown; damaged/wrong-schema/wrong-launch fail closed.
        qpath = launch_dir / agy_bridge.FOLLOWUPS_FILE
        raw = json.loads(qpath.read_text())
        raw['entries'][0]['state'] = 'agentapi_submitting'
        agy_bridge._write_private_json(qpath, raw)
        self.assertEqual(adapter.queued_prompts(session).value['coverage'], 'unknown')

        for label, bad in (
            ('damaged json', '{"schema": 1, "entries": ['),
            ('bool schema', json.dumps({'schema': True, 'launch_id': launch_id, 'entries': []})),
            ('other launch', json.dumps({'schema': 1, 'launch_id': str(uuid4()), 'entries': []})),
        ):
            with self.subTest(label):
                qpath.write_text(bad)
                qpath.chmod(0o600)
                res = adapter.queued_prompts(session)
                self.assertEqual(res.state, 'ok')
                self.assertEqual((res.value['coverage'], res.value['entries']), ('unknown', []))

    def test_transcript_reading_compaction_and_turn_projection(self):
        """Antigravity's TranscriptProvider and TurnEventProvider expose real transcript_full.jsonl/transcript.jsonl
        rows, labels, CHECKPOINT compaction context boundaries, rewrite detection and turn projection through core's
        public transcript reader without touching live processes or leaking symlinks."""
        from time import monotonic
        from multiverse.harnesses.types import TurnEnded, TurnJoined, TurnStarted
        from multiverse.runtime import transcripts as core_transcripts

        agent_id, launch_id, conv1, conv2 = str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        agent_dir.mkdir(parents=True)
        home = agy_storage.agy_home()
        (home / 'conversations').mkdir(parents=True, exist_ok=True)
        real_home = os.path.realpath(home)
        uni_id = read(self.root / 'universe.json')['id']
        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'reader', 'harness': 'agy', 'workspace': str(self.work),
            'universe_id': uni_id, 'native_session_provider': 'agy',
            'native_session_id': conv1, 'native_session_home': real_home,
        })
        write(agent_dir / 'runtime.json', {'launch_id': launch_id, 'state': 'running', 'status': 'idle'})

        # Before any transcript exists, info reports unavailable, view marks retry=True for event wait, readable=False.
        adapter = AgyAdapter.configured('agy', {})
        session = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        missing_info = core_transcripts.info(self.root, agent_dir)
        self.assertEqual(missing_info.state, 'unavailable')
        self.assertTrue(adapter.transcript_view(session).source.retry)
        self.assertFalse(adapter.transcript_readable(session))

        logs = home / 'brain' / conv1 / '.system_generated' / 'logs'
        logs.mkdir(parents=True, exist_ok=True)
        full_path = logs / 'transcript_full.jsonl'
        compact_path = logs / 'transcript.jsonl'
        rows_data = [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'created_at': '2026-11-22T12:00:00Z', 'content': '<USER_REQUEST>\nFirst task\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-22T12:00:01Z', 'model': 'gemini-4-neon-medium',
             'tool_calls': [{'name': 'run_command', 'args': {}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
             'created_at': '2026-11-22T12:00:02Z', 'content': 'command output'},
            {'step_index': 3, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
             'created_at': '2026-11-22T12:00:03Z',
             'content': '<SYSTEM_MESSAGE>\n[Message] sender=system content=Message from lead:\nmid-turn steer\n</SYSTEM_MESSAGE>'},
            {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-22T12:00:04Z', 'model': 'gemini-4-neon-medium', 'content': 'First answer'},
            {'step_index': 5, 'source': 'SYSTEM', 'type': 'CHECKPOINT', 'status': 'DONE',
             'created_at': '2026-11-22T12:01:00Z', 'content': '# Resuming from a compaction\nSummary body'},
            {'step_index': 6, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
             'created_at': '2026-11-22T12:01:05Z',
             'content': '<SYSTEM_MESSAGE>\nStop hook blocked termination: Message from peer:\nfollow-up turn\n</SYSTEM_MESSAGE>'},
            {'step_index': 7, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
             'created_at': '2026-11-22T12:01:06Z', 'content': 'Reminder: work efficiently'},
            {'step_index': 8, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-22T12:01:08Z', 'model': 'gemini-4-neon-medium', 'content': 'Second answer'},
        ]
        # Include one damaged JSONL line and one unfinished line (no trailing newline).
        full_path.write_text(
            ''.join(json.dumps(item) + '\n' for item in rows_data)
            + '{damaged json line\n'
            + '{"step_index": 99, "type": "USER_INPUT"'
        )
        # Compact sibling has fewer rows; transcript_full.jsonl must take precedence.
        compact_path.write_text(json.dumps(rows_data[0]) + '\n')

        info = core_transcripts.info(self.root, agent_dir)
        self.assertEqual(info.state, 'supported')
        self.assertEqual(info.format, 'agy-jsonl')
        self.assertEqual(info.rows, 10)  # 9 valid + 1 damaged; unfinished trailing line ignored
        self.assertEqual(info.turns, 2)
        self.assertEqual(info.context_rows, 5)  # CHECKPOINT (idx 5) through damaged row (idx 9)

        page = core_transcripts.rows(self.root, agent_dir, bodies=True)
        self.assertEqual(
            [row.label for row in page.rows],
            ['prompt', 'response', 'tool_result', 'mid_turn', 'response', 'compaction', 'prompt', 'injected', 'response', 'meta'],
        )
        self.assertEqual(page.rows[0].source, 'human')
        self.assertEqual(page.rows[3].source, 'plugin')
        self.assertTrue(page.rows[4].ends_turn)
        self.assertFalse(page.rows[4].in_context)
        self.assertTrue(page.rows[5].in_context)
        self.assertEqual(page.rows[6].source, 'plugin')
        self.assertEqual(page.rows[0].data['step_index'], 0)
        self.assertIsNone(page.rows[9].data)

        turn_page = core_transcripts.turns(self.root, agent_dir)
        self.assertEqual(len(turn_page.turns), 2)
        self.assertEqual(turn_page.turns[0].id, 'step-0')
        self.assertTrue(turn_page.turns[0].finished)
        self.assertIn('First task', turn_page.turns[0].preview)
        self.assertEqual(turn_page.turns[1].id, 'step-6')
        self.assertTrue(turn_page.turns[1].finished)

        # TurnEventProvider projects refs within the same view cleanly.
        edges = (
            TurnStarted(turn='step-0', ref='step-0', kind='prompt', source='person'),
            TurnJoined(turn='step-0', ref='step-3', source='harness'),
            TurnEnded(turn='step-0', ref='step-4', kind='prompt', state='finished'),
        )
        projected = core_transcripts.turn_references(
            self.root, agent_dir, launch_id, conv1, 0, edges, deadline=monotonic() + 5,
        )
        self.assertEqual(projected[0].turn, 'step-0')
        self.assertEqual(projected[0].ref, page.rows[0].cursor)
        self.assertEqual(projected[1].ref, page.rows[3].cursor)
        self.assertEqual(projected[2].ref, page.rows[4].cursor)

        # Tip slicing stops history at the chosen step and adjusts context_from; readable=True on regular transcript.
        self.assertTrue(adapter.transcript_readable(session))
        tipped = core_transcripts.info(self.root, agent_dir, tip='step-4')
        self.assertEqual((tipped.tip, tipped.turns, tipped.context_rows), ('step-4', 1, 5))

        # Rewriting the file invalidates earlier cursors cleanly with Changed('rewritten').
        rewritten_row = {**rows_data[0], 'content': '<USER_REQUEST>\nChanged\n</USER_REQUEST>'}
        full_path.write_text(json.dumps(rewritten_row) + '\n')
        with self.assertRaises(core_transcripts.Changed) as changed:
            core_transcripts.rows(self.root, agent_dir, after=page.rows[4].cursor, bodies=False)
        self.assertEqual(changed.exception.reason, 'rewritten')

        # Falling back to compact transcript.jsonl when transcript_full.jsonl is absent works cleanly.
        full_path.unlink()
        compact_info = core_transcripts.info(self.root, agent_dir)
        self.assertEqual((compact_info.state, compact_info.rows), ('supported', 1))

        # Background-task notifications (sender=<conv>/task-N) use source='task-notification', Antigravity's
        # MESSAGE_PRIORITY_LOW server-restart notice and other [Message] senders stay injected, and only
        # sender=system with high/unset priority confirms route='agentapi' delivery.
        full_path.unlink(missing_ok=True)
        task_text = 'Task task-213 completed'
        other_text = 'Subagent note'
        restart_text = (
            '[Notice] All your subagents and background tasks have been stopped due to server restart. '
            'If resuming work, please check on status and restart as needed.'
        )
        sys_text = 'Message from lead:\nactual agentapi delivery'
        env_rows = [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'created_at': '2026-11-24T10:00:00Z', 'content': '<USER_REQUEST>\nstart\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-24T10:00:01Z', 'content': 'done'},
            {'step_index': 2, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
             'created_at': '2026-11-24T10:00:02Z',
             'content': f'[Message] timestamp=2026-11-24T10:00:02Z sender={conv1}/task-213 content={task_text}'},
            {'step_index': 3, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
             'created_at': '2026-11-24T10:00:03Z',
             'content': f'[Message] timestamp=2026-11-24T10:00:03Z sender=other-agent content={other_text}'},
            {'step_index': 4, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
             'created_at': '2026-11-24T10:00:04Z',
             'content': (
                 'The following is a <SYSTEM_MESSAGE>...\n\n<SYSTEM_MESSAGE>\n'
                 f'[Message] timestamp=2026-11-24T10:00:04Z sender=system priority=MESSAGE_PRIORITY_LOW content={restart_text}\n'
                 '</SYSTEM_MESSAGE>'
             )},
            {'step_index': 5, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
             'created_at': '2026-11-24T10:00:05Z',
             'content': f'[Message] timestamp=2026-11-24T10:00:05Z sender=system priority=MESSAGE_PRIORITY_HIGH content={sys_text}'},
        ]
        full_path.write_text(''.join(json.dumps(item) + '\n' for item in env_rows))
        env_view = adapter.transcript_view(session)
        self.assertEqual(
            [(row.label, row.source) for row in env_view.rows[2:]],
            [('prompt', 'task-notification'), ('injected', None), ('injected', None), ('mid_turn', 'plugin')],
        )
        self.assertIs(agy_storage.transcript_has_message(
            conv1, home, text_sha256=agy_storage.message_hash(task_text), route='agentapi',
            since='2026-11-24T09:59:59Z',
        ), False)
        self.assertIs(agy_storage.transcript_has_message(
            conv1, home, text_sha256=agy_storage.message_hash(other_text), route='agentapi',
            since='2026-11-24T09:59:59Z',
        ), False)
        self.assertIs(agy_storage.transcript_has_message(
            conv1, home, text_sha256=agy_storage.message_hash(restart_text), route='agentapi',
            since='2026-11-24T09:59:59Z',
        ), False)
        self.assertIs(agy_storage.transcript_has_message(
            conv1, home, text_sha256=agy_storage.message_hash(sys_text), route='agentapi',
            since='2026-11-24T09:59:59Z',
        ), True)
        full_path.unlink()

        # Symlinked transcript fails closed with error (and readable=None) without falling back to transcript.jsonl.
        outside = self.work / 'outside.jsonl'
        outside.write_text(json.dumps(rows_data[0]) + '\n')
        full_path.symlink_to(outside)
        err_info = core_transcripts.info(self.root, agent_dir)
        self.assertEqual(err_info.state, 'error')
        self.assertIsNone(adapter.transcript_readable(session))

    def test_transcript_db_adoption_call_id_background_generic_fallback_wal_and_fail_closed(self):
        """JSONL drops tool call_id and freezes backgrounded run_command rows at RUNNING, while transcript.jsonl
        truncates payloads; transcripts.py must fill those three gaps from conversations/<uuid>.db with zero writes
        (including live WAL) and fail closed on unknown user_version, step_format, or symlinks."""
        import sqlite3
        from multiverse.harnesses.agy import db as agy_db, proto as agy_proto
        from multiverse.harnesses.types import TranscriptRowsChanged, TurnStarted
        from multiverse.runtime import transcripts as core_transcripts

        STEP = agy_proto.CortexStepType
        STATUS = agy_proto.CortexStepStatus
        SOURCE = agy_proto.CortexStepSource

        def mk_step(idx, step_type, payload_entry, *, status=STATUS.DONE, source=SOURCE.MODEL,
                    ts=1763812800, tool_call=None, error=None, task_details=None):
            meta = {'source': int(source), 'created_at': {'seconds': ts + idx, 'nanos': 0}}
            if tool_call is not None:
                meta['tool_call'] = tool_call
            body = {'type': int(step_type), 'status': int(status), 'metadata': meta}
            if payload_entry is not None:
                body[payload_entry[0]] = payload_entry[1]
            if error is not None:
                body['error'] = error
            if task_details is not None:
                body['task_details'] = task_details
            return agy_db.StepRow.from_step(idx, agy_proto.CortexStep.build(**body))

        agent_id, launch_id, conv = str(uuid4()), str(uuid4()), str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        agent_dir.mkdir(parents=True)
        home = agy_storage.agy_home()
        real_home = os.path.realpath(home)
        db_path = home / 'conversations' / f'{conv}.db'
        db_path.parent.mkdir(parents=True, exist_ok=True)
        logs = home / 'brain' / conv / '.system_generated' / 'logs'
        logs.mkdir(parents=True, exist_ok=True)
        full_path = logs / 'transcript_full.jsonl'
        compact_path = logs / 'transcript.jsonl'

        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'db-reader', 'harness': 'agy', 'workspace': str(self.work),
            'universe_id': read(self.root / 'universe.json')['id'], 'native_session_provider': 'agy',
            'native_session_id': conv, 'native_session_home': real_home,
        })
        write(agent_dir / 'runtime.json', {'launch_id': launch_id, 'state': 'running', 'status': 'idle'})
        adapter = AgyAdapter.configured('agy', {})
        session = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)

        meta = agy_db.TrajectoryMeta(f'traj-{conv}', conv)
        final_output = 'FULL_FINAL_OUTPUT_12345_' + 'z' * 120
        db_steps = [
            mk_step(0, STEP.USER_INPUT, ('user_input', {'user_response': 'Run checks'}), source=SOURCE.USER_EXPLICIT),
            mk_step(1, STEP.PLANNER_RESPONSE, ('planner_response', {
                'response': '', 'tool_calls': [{'id': 'call-old', 'name': 'read_file', 'arguments_json': '{"path":"a"}'}],
            })),
            # Pre-compaction CLEARED step in DB (empty payload): JSONL keeps DONE + full content while call_id fills in.
            mk_step(2, STEP.GENERIC, ('generic', {'result': {'result': ''}}), status=STATUS.CLEARED,
                    tool_call={'id': 'call-old', 'name': 'read_file'}),
            mk_step(3, STEP.CHECKPOINT, ('checkpoint', {'session_summary': 'Compacted summary'}), source=SOURCE.SYSTEM),
            mk_step(4, STEP.PLANNER_RESPONSE, ('planner_response', {
                'tool_calls': [
                    {'id': 'call-bg-done', 'name': 'run_command', 'arguments_json': '{"CommandLine":"make test"}'},
                    {'id': 'call-bg-cancel', 'name': 'run_command', 'arguments_json': '{"CommandLine":"sleep 99"}'},
                ],
            })),
            mk_step(5, STEP.GENERIC, ('generic', {'args': [{'key': 'CommandLine', 'value': 'make test'}], 'result': {
                'result': final_output, 'full_output_uri': 'file:///tmp/out.log',
            }}), status=STATUS.DONE, tool_call={'id': 'call-bg-done', 'name': 'run_command'},
                    task_details={'id': f'{conv}/task-1'}),
            mk_step(6, STEP.GENERIC, ('generic', {'result': {'result': 'partial before cancel'}}),
                    status=STATUS.CANCELED, tool_call={'id': 'call-bg-cancel', 'name': 'run_command'},
                    error={'short_error': 'Command canceled by user'}, task_details={'id': f'{conv}/task-2'}),
            mk_step(7, STEP.SYSTEM_MESSAGE, ('system_message', {'agent_message': {
                'sender': f'{conv}/task-1', 'content': 'Task task-1 finished', 'priority': 3,
            }}), source=SOURCE.SYSTEM),
            mk_step(8, STEP.SYSTEM_MESSAGE, ('system_message', {'agent_message': {
                'sender': 'system', 'content': '[Notice] All your subagents and background tasks have been stopped due to server restart.',
                'priority': 1,
            }}), source=SOURCE.SYSTEM),
            mk_step(9, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'All done.'})),
            mk_step(10, STEP.ERROR_MESSAGE, ('error_message', {'error': {'short_error': 'quota exceeded'}}),
                    source=SOURCE.SYSTEM),
        ]
        db_path.write_bytes(agy_db.write_database(meta, db_steps))

        jsonl_rows = [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'created_at': '2025-11-22T12:00:00Z', 'content': '<USER_REQUEST>\nRun checks\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2025-11-22T12:00:01Z', 'tool_calls': [{'name': 'read_file', 'args': {'path': 'a'}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
             'created_at': '2025-11-22T12:00:02Z', 'content': 'PRESERVED_PRE_COMPACT_CONTENT'},
            {'step_index': 3, 'source': 'SYSTEM', 'type': 'CHECKPOINT', 'status': 'DONE',
             'created_at': '2025-11-22T12:00:03Z', 'content': 'Compacted summary'},
            {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2025-11-22T12:00:04Z', 'tool_calls': [{'name': 'run_command', 'args': {}}]},
            {'step_index': 5, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING',
             'created_at': '2025-11-22T12:00:05Z', 'content': 'Tool is running as a background task...'},
            {'step_index': 6, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING',
             'created_at': '2025-11-22T12:00:06Z', 'content': 'Tool is running as a background task...'},
            {'step_index': 7, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
             'created_at': '2025-11-22T12:00:07Z',
             'content': f'[Message] timestamp=2025-11-22T12:00:07Z sender={conv}/task-1 priority=MESSAGE_PRIORITY_HIGH content=Task task-1 finished'},
            {'step_index': 8, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
             'created_at': '2025-11-22T12:00:08Z',
             'content': '[Message] timestamp=2025-11-22T12:00:08Z sender=system priority=MESSAGE_PRIORITY_LOW content=[Notice] All your subagents and background tasks have been stopped due to server restart.'},
            {'step_index': 9, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2025-11-22T12:00:09Z', 'content': 'All done.'},
        ]
        full_path.write_text(''.join(json.dumps(r) + '\n' for r in jsonl_rows))
        compact_path.write_text(json.dumps({**jsonl_rows[0], 'content': 'TRUNCATED_COMPACT'}) + '\n')

        with self.subTest('running and finishing background steps keep log positions and cursors stable'):
            running_steps = list(db_steps)
            running_steps[5] = mk_step(
                5, STEP.GENERIC, ('generic', {'result': {'result': 'stream line 1'}}),
                status=STATUS.RUNNING, tool_call={'id': 'call-bg-done', 'name': 'run_command'},
                task_details={'id': f'{conv}/task-1'},
            )
            running_steps[6] = mk_step(
                6, STEP.GENERIC, ('generic', {'result': {'result': 'running 2'}}),
                status=STATUS.RUNNING, tool_call={'id': 'call-bg-cancel', 'name': 'run_command'},
                task_details={'id': f'{conv}/task-2'},
            )
            db_path.write_bytes(agy_db.write_database(meta, running_steps))
            run_view1 = adapter.transcript_view(session)
            self.assertFalse(run_view1.source.stable_rows)
            self.assertEqual(run_view1.rows[5].call_id, 'call-bg-done')
            run_page = core_transcripts.rows(self.root, agent_dir)
            run_turns = core_transcripts.turns(self.root, agent_dir)
            self.assertEqual(
                (run_page.rows[5].data['status'], run_page.rows[5].data['content'], run_page.rows[5].data['call_id']),
                ('RUNNING', 'Tool is running as a background task...', 'call-bg-done'),
            )
            running_steps[5] = mk_step(
                5, STEP.GENERIC, ('generic', {'result': {'result': 'stream line 1\nstream line 2'}}),
                status=STATUS.RUNNING, tool_call={'id': 'call-bg-done', 'name': 'run_command'},
                task_details={'id': f'{conv}/task-1'},
            )
            db_path.write_bytes(agy_db.write_database(meta, running_steps))
            run_view2 = adapter.transcript_view(session)
            self.assertEqual([r.position for r in run_view2.rows], [r.position for r in run_view1.rows])
            self.assertEqual(core_transcripts.rows(self.root, agent_dir, after=run_page.next).rows, ())
            self.assertEqual(
                adapter.transcript_bodies(session, run_view1, [5, 9], max_bytes=1 << 20)[0]['status'], 'RUNNING',
            )
            # Finishing step 5 in .db overlays its DONE output without moving any JSONL position or breaking cursors.
            finished_steps = list(running_steps)
            finished_steps[5] = db_steps[5]
            db_path.write_bytes(agy_db.write_database(meta, finished_steps))
            fin_view = adapter.transcript_view(session)
            self.assertEqual([r.position for r in fin_view.rows], [r.position for r in run_view1.rows])
            self.assertEqual(core_transcripts.rows(self.root, agent_dir, after=run_page.next).rows, ())
            self.assertEqual(core_transcripts.turns(self.root, agent_dir, after=run_turns.next).turns, ())
            self.assertEqual(core_transcripts.rows(self.root, agent_dir).rows[5].data['content'], final_output)
            # Appending a new turn after step 5 finishes is read cleanly from the earlier cursors.
            appended_row = {
                'step_index': 11, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                'created_at': '2025-11-22T12:00:11Z', 'content': '<USER_REQUEST>\nnext turn\n</USER_REQUEST>',
            }
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in [*jsonl_rows, appended_row]))
            self.assertEqual(
                [r.ref for r in core_transcripts.rows(self.root, agent_dir, after=run_page.next).rows], ['step-11'],
            )
            self.assertEqual(
                [t.id for t in core_transcripts.turns(self.root, agent_dir, after=run_turns.next).turns], ['step-11'],
            )
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in jsonl_rows))
            db_path.write_bytes(agy_db.write_database(meta, db_steps))

        with self.subTest('gaps 1 and 2: call_id, CLEARED preservation, overlays, caps, and position/trajectory guards'):
            view = adapter.transcript_view(session)
            self.assertEqual((view.source.state, view.source.format), ('supported', 'agy-jsonl'))
            self.assertEqual(view.rows[2].call_id, 'call-old')
            self.assertEqual(view.rows[5].call_id, 'call-bg-done')
            self.assertEqual(view.rows[6].call_id, 'call-bg-cancel')
            # Step 6 CANCELED in DB ends the prior turn before step 7 task-notification SYSTEM_MESSAGE.
            self.assertEqual((view.rows[7].label, view.rows[7].source), ('prompt', 'task-notification'))
            bodies = adapter.transcript_bodies(session, view, [2, 5, 6], max_bytes=1 << 20)
            self.assertEqual((bodies[0]['status'], bodies[0]['content'], bodies[0]['call_id']),
                             ('DONE', 'PRESERVED_PRE_COMPACT_CONTENT', 'call-old'))
            self.assertEqual((bodies[1]['status'], bodies[1]['content'], bodies[1]['call_id'], bodies[1]['full_output_uri']),
                             ('DONE', final_output, 'call-bg-done', 'file:///tmp/out.log'))
            self.assertEqual((bodies[2]['status'], bodies[2]['error'], bodies[2]['call_id']),
                             ('CANCELED', 'Command canceled by user', 'call-bg-cancel'))
            # Respect max_bytes cap after overlaying final output (raw JSONL fits, overlaid body exceeds cap)
            # and after injecting call_id onto a non-overlaid row.
            overlay_cap = view._entries[5].size + 16
            self.assertLessEqual(view._entries[5].size, overlay_cap)
            self.assertGreater(len(json.dumps(bodies[1]).encode('utf-8')), overlay_cap)
            self.assertEqual(adapter.transcript_bodies(session, view, [5], max_bytes=overlay_cap), [None])
            self.assertEqual(adapter.transcript_bodies(session, view, [2], max_bytes=view._entries[2].size), [None])
            # Rotating trajectory_id alone on the JSONL+overlay path invalidates bodies().
            db_path.write_bytes(agy_db.write_database(agy_db.TrajectoryMeta('traj-rewound', conv), db_steps))
            with self.assertRaises(TranscriptRowsChanged):
                adapter.transcript_bodies(session, view, [5], max_bytes=1 << 20)
            db_path.write_bytes(agy_db.write_database(meta, db_steps))
            # Mutating the overlaid DB row keeps JSONL positions and cursors intact while still failing stale bodies().
            page_before = core_transcripts.rows(self.root, agent_dir)
            updated_steps = list(db_steps)
            updated_steps[5] = mk_step(
                5, STEP.GENERIC, ('generic', {'result': {'result': 'CHANGED_AFTER_VIEW'}}),
                status=STATUS.DONE, tool_call={'id': 'call-bg-done', 'name': 'run_command'},
                task_details={'id': f'{conv}/task-1'},
            )
            db_path.write_bytes(agy_db.write_database(meta, updated_steps))
            view_after = adapter.transcript_view(session)
            self.assertEqual(view_after.rows[5].position, view.rows[5].position)
            self.assertEqual(view_after.rows[9].position, view.rows[9].position)
            self.assertEqual(core_transcripts.rows(self.root, agent_dir, after=page_before.next).rows, ())
            self.assertEqual(core_transcripts.rows(self.root, agent_dir).rows[5].data['content'], 'CHANGED_AFTER_VIEW')
            with self.assertRaises(TranscriptRowsChanged):
                adapter.transcript_bodies(session, view, [5], max_bytes=1 << 20)
            db_path.write_bytes(agy_db.write_database(meta, db_steps))

        with self.subTest('rewound step whose .db type is no longer GENERIC never supplies call_id or overlay'):
            rw_steps = [
                mk_step(0, STEP.USER_INPUT, ('user_input', {'user_response': 'after rewind'}), source=SOURCE.USER_EXPLICIT),
                mk_step(1, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'not generic'}),
                        status=STATUS.CANCELED, tool_call={'id': 'call-wrong-type', 'name': 'read_file'},
                        task_details={'id': f'{conv}/task-wrong'}),
                mk_step(2, STEP.SYSTEM_MESSAGE, ('system_message', {'agent_message': {
                    'sender': f'{conv}/task-1', 'content': 'Task finished', 'priority': 3,
                }}), source=SOURCE.SYSTEM),
            ]
            rw_jsonl = [
                {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:00Z', 'content': '<USER_REQUEST>\nafter rewind\n</USER_REQUEST>'},
                {'step_index': 1, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING',
                 'created_at': '2025-11-22T12:00:01Z', 'content': 'stale pre-rewind generic'},
                {'step_index': 2, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:02Z',
                 'content': f'[Message] timestamp=2025-11-22T12:00:02Z sender={conv}/task-1 priority=MESSAGE_PRIORITY_HIGH content=Task finished'},
            ]
            db_path.write_bytes(agy_db.write_database(meta, rw_steps))
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in rw_jsonl))
            rw_view = adapter.transcript_view(session)
            self.assertIsNone(rw_view.rows[1].call_id)
            self.assertEqual((rw_view.rows[2].label, rw_view.rows[2].source), ('mid_turn', 'task-notification'))
            # Mutating the non-GENERIC DB step leaves row 1's position and body untouched.
            rw_steps[1] = mk_step(1, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'edited'}),
                                  status=STATUS.CANCELED, tool_call={'id': 'call-wrong-type', 'name': 'read_file'},
                                  task_details={'id': f'{conv}/task-wrong'})
            db_path.write_bytes(agy_db.write_database(meta, rw_steps))
            self.assertEqual(adapter.transcript_view(session).rows[1].position, rw_view.rows[1].position)
            rw_body = adapter.transcript_bodies(session, rw_view, [1], max_bytes=1 << 20)[0]
            self.assertEqual((rw_body['status'], rw_body['content']), ('RUNNING', 'stale pre-rewind generic'))
            self.assertNotIn('call_id', rw_body)
            db_path.write_bytes(agy_db.write_database(meta, db_steps))
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in jsonl_rows))

        with self.subTest('gap 3: missing transcript_full.jsonl reads .db instead of lossy transcript.jsonl'):
            full_path.unlink()
            info = core_transcripts.info(self.root, agent_dir)
            self.assertEqual((info.state, info.format, info.rows), ('supported', 'agy-db-v1', 11))
            self.assertTrue(adapter.transcript_readable(session))
            db_view = adapter.transcript_view(session)
            self.assertEqual(db_view.rows[2].call_id, 'call-old')
            self.assertEqual(db_view.rows[5].call_id, 'call-bg-done')
            self.assertEqual(db_view.rows[3].label, 'compaction')
            self.assertEqual(db_view.context_from, 3)
            self.assertEqual((db_view.rows[7].label, db_view.rows[7].source), ('prompt', 'task-notification'))
            self.assertEqual((db_view.rows[8].label, db_view.rows[8].source), ('injected', None))
            self.assertTrue(db_view.rows[9].ends_turn)
            db_bodies = adapter.transcript_bodies(session, db_view, [0, 4, 5, 6, 10], max_bytes=1 << 20)
            self.assertEqual(db_bodies[0]['content'], 'Run checks')
            self.assertEqual(db_bodies[1]['tool_calls'][0]['id'], 'call-bg-done')
            self.assertEqual((db_bodies[2]['status'], db_bodies[2]['content'], db_bodies[2]['args']),
                             ('DONE', final_output, {'CommandLine': 'make test'}))
            self.assertEqual((db_bodies[3]['status'], db_bodies[3]['error']), ('CANCELED', 'Command canceled by user'))
            self.assertEqual(db_bodies[4]['error'], 'quota exceeded')
            proj = adapter.project_turn_event(session, db_view, TurnStarted(turn='step-0', ref='step-0', kind='prompt', source='person'))
            self.assertEqual(proj.row_position, db_view.rows[0].position)
            # Appending a new step preserves bodies() on earlier rows; rewriting or rotating trajectory_id invalidates.
            appended = mk_step(11, STEP.USER_INPUT, ('user_input', {'user_response': 'later'}), source=SOURCE.USER_EXPLICIT)
            db_path.write_bytes(agy_db.write_database(meta, [*db_steps, appended]))
            self.assertEqual(adapter.transcript_bodies(session, db_view, [0], max_bytes=1 << 20)[0]['content'], 'Run checks')
            db_path.write_bytes(agy_db.write_database(agy_db.TrajectoryMeta('traj-rewound', conv), db_steps))
            with self.assertRaises(TranscriptRowsChanged):
                adapter.transcript_bodies(session, db_view, [0], max_bytes=1 << 20)
            db_path.write_bytes(agy_db.write_database(meta, db_steps))

        with self.subTest('live WAL reads committed updates with zero writes and no -shm created'):
            stage_db = self.work / 'wal-stage.db'
            stage_db.write_bytes(agy_db.write_database(meta, db_steps))
            wal_step = mk_step(
                5, STEP.GENERIC, ('generic', {'result': {'result': 'LIVE_WAL_OUTPUT_999'}}),
                status=STATUS.DONE, tool_call={'id': 'call-bg-done', 'name': 'run_command'},
                task_details={'id': f'{conv}/task-1'},
            )
            wal_path = home / 'conversations' / f'{conv}.db-wal'
            shm_path = home / 'conversations' / f'{conv}.db-shm'
            conn = sqlite3.connect(str(stage_db))
            try:
                conn.execute('PRAGMA journal_mode=WAL')
                conn.execute('PRAGMA wal_autocheckpoint=0')
                conn.execute(
                    'UPDATE steps SET status = ?, step_payload = ?, task_details = ? WHERE idx = 5',
                    (wal_step.status, wal_step.step_payload, wal_step.task_details),
                )
                conn.execute('INSERT INTO gen_metadata VALUES (1, ?, 65536)', (bytes(65536),))
                conn.commit()
                stage_wal = self.work / 'wal-stage.db-wal'
                self.assertTrue(stage_wal.exists() and stage_wal.stat().st_size > 0)
                db_path.write_bytes(stage_db.read_bytes())
                wal_path.write_bytes(stage_wal.read_bytes())
            finally:
                conn.close()
            shm_path.unlink(missing_ok=True)
            before_names = set(p.name for p in (home / 'conversations').iterdir())
            before_stat = (db_path.stat().st_mtime_ns, db_path.read_bytes(), wal_path.stat().st_mtime_ns, wal_path.read_bytes())
            # Verify both .db fallback and JSONL+overlay read the live WAL frame without writing anything or creating -shm.
            wal_view = adapter.transcript_view(session)
            self.assertEqual(adapter.transcript_bodies(session, wal_view, [5], max_bytes=1 << 20)[0]['content'], 'LIVE_WAL_OUTPUT_999')
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in jsonl_rows))
            wal_jsonl_view = adapter.transcript_view(session)
            self.assertEqual(adapter.transcript_bodies(session, wal_jsonl_view, [5], max_bytes=1 << 20)[0]['content'], 'LIVE_WAL_OUTPUT_999')
            self.assertFalse(shm_path.exists())
            self.assertEqual(set(p.name for p in (home / 'conversations').iterdir()), before_names)
            self.assertEqual((db_path.stat().st_mtime_ns, db_path.read_bytes(), wal_path.stat().st_mtime_ns, wal_path.read_bytes()), before_stat)
            # An oversized live DB, WAL, or WAL-grown image degrades cleanly to plain JSONL (with reason visible),
            # and still fails closed when transcript_full.jsonl is absent.
            for label, limit_attr, limit_val in (
                ('db-file', 'MAX_DATABASE_BYTES', db_path.stat().st_size - 1),
                ('wal-file', 'MAX_WAL_BYTES', wal_path.stat().st_size - 1),
                ('wal-grown-pages', 'MAX_DATABASE_BYTES', db_path.stat().st_size),
            ):
                with patch.object(agy_db, limit_attr, limit_val):
                    big_view = adapter.transcript_view(session)
                    self.assertEqual((big_view.source.state, big_view.source.format), ('supported', 'agy-jsonl'), label)
                    self.assertIn('size limit', big_view.source.reason, label)
                    self.assertIsNone(big_view.rows[5].call_id, label)
                    big_page = core_transcripts.rows(self.root, agent_dir)
                    self.assertEqual(len(big_page.rows), len(jsonl_rows), label)
                    self.assertEqual(big_page.rows[5].data['status'], 'RUNNING', label)
                    self.assertTrue(adapter.transcript_readable(session), label)
                    full_path.unlink()
                    try:
                        self.assertEqual(adapter.transcript_view(session).source.state, 'error', label)
                        self.assertIsNone(adapter.transcript_readable(session), label)
                    finally:
                        full_path.write_text(''.join(json.dumps(r) + '\n' for r in jsonl_rows))
            wal_path.unlink(missing_ok=True)
            shm_path.unlink(missing_ok=True)

        with self.subTest('unknown DB schema degrades cleanly on JSONL, fails closed on .db-only and transient/symlink errors'):
            schema_mutations = (
                ('user_version', lambda c: c.execute('PRAGMA user_version = 2')),
                ('step_format', lambda c: c.execute('UPDATE steps SET step_format = 1 WHERE idx = 2')),
                ('extra_table', lambda c: c.execute('CREATE TABLE extra_v2 (id INTEGER PRIMARY KEY)')),
            )
            # With transcript_full.jsonl present, unknown DB version/schema/step_format reads plain JSONL without DB fields.
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in jsonl_rows))
            for kind, mutate in schema_mutations:
                db_path.write_bytes(agy_db.write_database(meta, db_steps))
                conn = sqlite3.connect(str(db_path))
                try:
                    mutate(conn)
                    conn.commit()
                finally:
                    conn.close()
                degraded_view = adapter.transcript_view(session)
                self.assertEqual((degraded_view.source.state, degraded_view.source.format), ('supported', 'agy-jsonl'), kind)
                self.assertTrue(degraded_view.source.reason, kind)
                self.assertEqual(len(degraded_view.rows), len(jsonl_rows), kind)
                self.assertIsNone(degraded_view.rows[2].call_id, kind)
                self.assertIsNone(degraded_view.rows[5].call_id, kind)
                page = core_transcripts.rows(self.root, agent_dir)
                self.assertEqual(len(page.rows), len(jsonl_rows), kind)
                self.assertEqual(
                    (page.rows[5].data['status'], page.rows[5].data['content']),
                    ('RUNNING', 'Tool is running as a background task...'),
                )
                self.assertTrue(adapter.transcript_readable(session), kind)

            # Transient concurrent DB change still fails closed on the JSONL path (positions must not flip back and forth).
            db_path.write_bytes(agy_db.write_database(meta, db_steps))
            with patch.object(agy_db, 'open_database', side_effect=agy_db._ChangedSnapshot('Antigravity database changed while reading')):
                self.assertEqual(adapter.transcript_view(session).source.state, 'error')
                self.assertIsNone(adapter.transcript_readable(session))

            # Without transcript_full.jsonl (.db is the source), unknown version/schema/step_format still fails closed
            # instead of falling back to lossy transcript.jsonl.
            full_path.unlink(missing_ok=True)
            for kind, mutate in schema_mutations:
                db_path.write_bytes(agy_db.write_database(meta, db_steps))
                conn = sqlite3.connect(str(db_path))
                try:
                    mutate(conn)
                    conn.commit()
                finally:
                    conn.close()
                bad_view = adapter.transcript_view(session)
                self.assertEqual(bad_view.source.state, 'error', (kind, bad_view.source))
                self.assertIsNone(adapter.transcript_readable(session), kind)

            # Symlinked .db fails closed on both JSONL and .db-only paths.
            real_db = self.work / 'real-outside.db'
            real_db.write_bytes(agy_db.write_database(meta, db_steps))
            db_path.unlink()
            db_path.symlink_to(real_db)
            for has_full in (True, False):
                if has_full:
                    full_path.write_text(''.join(json.dumps(r) + '\n' for r in jsonl_rows))
                else:
                    full_path.unlink(missing_ok=True)
                self.assertEqual(adapter.transcript_view(session).source.state, 'error', has_full)
                self.assertIsNone(adapter.transcript_readable(session), has_full)

            # Expired reader cancels cleanly during .db reads.
            full_path.unlink(missing_ok=True)
            db_path.unlink()
            db_path.write_bytes(agy_db.write_database(meta, db_steps))
            class _Cancelled(RuntimeError):
                pass
            class _ExpiredReader:
                deadline = 0.0
                def check(self):
                    raise _Cancelled('expired')
            with self.assertRaises(_Cancelled):
                adapter.transcript_view(session, reader=_ExpiredReader())

        with self.subTest('task_notification, agent_message, and PLANNER_RESPONSE ERROR/INVALID with retry match normalization_view'):
            from multiverse.harnesses.agy import norm_provider as agy_norm_provider

            peer_uuid = str(uuid4())
            parity_steps = [
                mk_step(0, STEP.USER_INPUT, ('user_input', {'user_response': 'start'}), source=SOURCE.USER_EXPLICIT),
                mk_step(1, STEP.PLANNER_RESPONSE, ('planner_response', {
                    'tool_calls': [{'id': 'call-err', 'name': 'read_file', 'arguments_json': '{}'}],
                }), status=STATUS.ERROR),
                mk_step(2, STEP.USER_INPUT, ('user_input', {'user_response': 'after error'}), source=SOURCE.SYSTEM_SDK),
                mk_step(3, STEP.PLANNER_RESPONSE, ('planner_response', {'response': ''}), status=STATUS.INVALID),
                mk_step(4, STEP.SYSTEM_MESSAGE, ('system_message', {
                    'event_type': 'task_notification',
                    'message': '[Message] timestamp=2025-11-22T12:00:04Z sender=bc3 priority=MESSAGE_PRIORITY_HIGH content=Task id "bc3" completed.',
                    'agent_message': {'sender': 'bc3', 'content': 'Task id "bc3" completed.', 'priority': 3},
                }), source=SOURCE.SYSTEM),
                mk_step(5, STEP.SYSTEM_MESSAGE, ('system_message', {
                    'event_type': 'task_notification',
                    'message': '[Message] timestamp=2025-11-22T12:00:05Z sender=bc4 priority=MESSAGE_PRIORITY_HIGH content=Task id "bc4" completed.',
                }), source=SOURCE.SYSTEM),
                mk_step(6, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'all done'}), status=STATUS.DONE),
                mk_step(7, STEP.SYSTEM_MESSAGE, ('system_message', {
                    'event_type': 'task_notification',
                    'message': (
                        '[Message] timestamp=2025-11-22T12:00:07Z sender=system priority=MESSAGE_PRIORITY_LOW '
                        'content=[Notice] All your subagents and background tasks have been stopped due to server restart.'
                    ),
                }), source=SOURCE.SYSTEM),
                mk_step(8, STEP.SYSTEM_MESSAGE, ('system_message', {
                    'event_type': 'task_notification',
                    'agent_message': {'sender': 'sched-1', 'content': 'check status', 'priority': 3},
                }), source=SOURCE.SYSTEM),
                mk_step(9, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'checked'}), status=STATUS.DONE),
                mk_step(10, STEP.SYSTEM_MESSAGE, ('system_message', {
                    'event_type': 'agent_message',
                    'message': '[Message] timestamp=2025-11-22T12:00:10Z sender=lead priority=MESSAGE_PRIORITY_HIGH content=please review',
                    'agent_message': {'sender': 'lead', 'content': 'please review', 'priority': 3},
                }), source=SOURCE.SYSTEM),
                mk_step(11, STEP.SYSTEM_MESSAGE, ('system_message', {
                    'event_type': 'agent_message',
                    'message': f'[Message] timestamp=2025-11-22T12:00:11Z sender={peer_uuid} priority=MESSAGE_PRIORITY_HIGH content=mid-turn note',
                }), source=SOURCE.SYSTEM),
                mk_step(12, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'reviewed'}), status=STATUS.DONE),
                mk_step(13, STEP.SYSTEM_MESSAGE, ('system_message', {
                    'event_type': 'agent_message',
                    'message': (
                        '[Message] timestamp=2025-11-22T12:00:13Z sender=system priority=MESSAGE_PRIORITY_LOW '
                        'content=[Notice] All your subagents and background tasks have been stopped due to server restart.'
                    ),
                }), source=SOURCE.SYSTEM),
            ]
            full_path.unlink(missing_ok=True)
            db_path.write_bytes(agy_db.write_database(agy_db.TrajectoryMeta(f'traj-parity-{conv}', conv), parity_steps))
            pview = adapter.transcript_view(session)
            self.assertFalse(pview.source.stable_rows)
            self.assertEqual(
                [(r.label, r.source, r.stop, r.ends_turn) for r in pview.rows],
                [
                    ('prompt', 'human', None, False),
                    ('response', None, 'error', False),
                    ('prompt', 'plugin', None, False),
                    ('response', None, 'error', False),
                    ('prompt', 'task-notification', None, False),
                    ('mid_turn', 'task-notification', None, False),
                    ('response', None, 'end_turn', True),
                    ('injected', None, None, False),
                    ('prompt', 'task-notification', None, False),
                    ('response', None, 'end_turn', True),
                    ('prompt', 'peer', None, False),
                    ('mid_turn', 'peer', None, False),
                    ('response', None, 'end_turn', True),
                    ('injected', None, None, False),
                ],
            )
            ord_turns = [t.id for t in core_transcripts.turns(self.root, agent_dir).turns]
            norm_view = agy_norm_provider.view(session)
            norm_turns = [norm_view.rows[i].ref for i in norm_view.history if norm_view.rows[i].label in ('prompt', 'command')]
            self.assertEqual(ord_turns, ['step-0', 'step-2', 'step-4', 'step-8', 'step-10'])
            self.assertEqual(ord_turns, norm_turns)

            # An explicit unrecognized event_type never falls back to _TASK_SENDER or _AGENT_SENDER.
            non_task_steps = [
                mk_step(0, STEP.USER_INPUT, ('user_input', {'user_response': 'start'}), source=SOURCE.USER_EXPLICIT),
                mk_step(1, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'done'}), status=STATUS.DONE),
                mk_step(2, STEP.SYSTEM_MESSAGE, ('system_message', {
                    'event_type': 'custom_notice',
                    'message': f'[Message] timestamp=2025-11-22T12:00:02Z sender={conv}/task-9 priority=MESSAGE_PRIORITY_HIGH content=hi',
                }), source=SOURCE.SYSTEM),
                mk_step(3, STEP.SYSTEM_MESSAGE, ('system_message', {
                    'event_type': 'custom_notice',
                    'message': f'[Message] timestamp=2025-11-22T12:00:03Z sender={peer_uuid} priority=MESSAGE_PRIORITY_HIGH content=hi',
                }), source=SOURCE.SYSTEM),
            ]
            db_path.write_bytes(agy_db.write_database(agy_db.TrajectoryMeta(f'traj-custom-{conv}', conv), non_task_steps))
            cview = adapter.transcript_view(session)
            self.assertEqual([(cview.rows[2].label, cview.rows[2].source), (cview.rows[3].label, cview.rows[3].source)],
                             [('injected', None), ('injected', None)])

            # Auto-retry after PLANNER_RESPONSE ERROR keeps the turn open and matches normalization_view, both cut
            # right after the retried tool call and at the end (and across an injected wake ping).
            retry_call = {'response': 'On it', 'tool_calls': [{'id': 'c1', 'name': 'run_command', 'arguments_json': '{}'}]}
            retry_steps = [
                mk_step(0, STEP.USER_INPUT, ('user_input', {'user_response': 'build'}), source=SOURCE.USER_EXPLICIT),
                mk_step(1, STEP.PLANNER_RESPONSE, ('planner_response', {'response': ''}), status=STATUS.ERROR),
                mk_step(2, STEP.ERROR_MESSAGE, None, source=SOURCE.SYSTEM),
                mk_step(3, STEP.SYSTEM_MESSAGE, ('system_message', {
                    'message': f'[Message] timestamp=2025-11-22T12:00:03Z sender=system priority=MESSAGE_PRIORITY_HIGH content={agy_storage.WAKE_PING}',
                }), source=SOURCE.SYSTEM),
                mk_step(4, STEP.PLANNER_RESPONSE, ('planner_response', retry_call), status=STATUS.DONE),
                mk_step(5, STEP.USER_INPUT, ('user_input', {'user_response': 'also test'}), source=SOURCE.SYSTEM_SDK),
                mk_step(6, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'All done'}), status=STATUS.DONE),
            ]
            retry_jsonl = [
                {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:00Z', 'content': '<USER_REQUEST>\nbuild\n</USER_REQUEST>'},
                {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'ERROR',
                 'created_at': '2025-11-22T12:00:01Z'},
                {'step_index': 2, 'source': 'SYSTEM', 'type': 'ERROR_MESSAGE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:02Z', 'content': 'overloaded'},
                {'step_index': 3, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:03Z',
                 'content': f'[Message] timestamp=2025-11-22T12:00:03Z sender=system priority=MESSAGE_PRIORITY_HIGH content={agy_storage.WAKE_PING}'},
                {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:04Z', 'content': 'On it',
                 'tool_calls': [{'name': 'run_command', 'args': {}}]},
                {'step_index': 5, 'source': 'SYSTEM_SDK', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:05Z', 'content': '<USER_REQUEST>\nalso test\n</USER_REQUEST>'},
                {'step_index': 6, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:06Z', 'content': 'All done'},
            ]
            for cut, want_finished in ((5, False), (7, True)):
                full_path.unlink(missing_ok=True)
                db_path.write_bytes(agy_db.write_database(agy_db.TrajectoryMeta(f'traj-retry-{cut}-{conv}', conv), retry_steps[:cut]))
                db_turns = core_transcripts.turns(self.root, agent_dir).turns
                rnv = agy_norm_provider.view(session)
                self.assertEqual([(t.id, t.rows, t.finished) for t in db_turns], [('step-0', cut, want_finished)], ('db', cut))
                self.assertEqual(
                    [rnv.rows[i].ref for i in rnv.history if rnv.rows[i].label in ('prompt', 'command')], ['step-0'], ('norm', cut),
                )
                if cut == 7:
                    self.assertEqual((adapter.transcript_view(session).rows[5].label, adapter.transcript_view(session).rows[5].source),
                                     ('mid_turn', 'plugin'))
                db_path.unlink()
                full_path.write_text(''.join(json.dumps(r) + '\n' for r in retry_jsonl[:cut]))
                log_turns = core_transcripts.turns(self.root, agent_dir).turns
                self.assertEqual([(t.id, t.rows, t.finished) for t in log_turns], [('step-0', cut, want_finished)], ('jsonl', cut))
                if cut == 7:
                    self.assertEqual((adapter.transcript_view(session).rows[5].label, adapter.transcript_view(session).rows[5].source),
                                     ('mid_turn', 'plugin'))

            # JSONL path: step-0 plain-UUID agent_message starts turn step-0 (no preamble), mid-turn plain-UUID joins,
            # non-UUID sender stays injected, and PLANNER_RESPONSE ERROR/INVALID close before SYSTEM_SDK (even after wake ping).
            peer_jsonl = [
                {'step_index': 0, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:00Z',
                 'content': f'[Message] timestamp=2025-11-22T12:00:00Z sender={peer_uuid} priority=MESSAGE_PRIORITY_HIGH content=subagent task'},
                {'step_index': 1, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:01Z',
                 'content': f'[Message] timestamp=2025-11-22T12:00:01Z sender={peer_uuid} priority=MESSAGE_PRIORITY_HIGH content=extra note'},
                {'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'ERROR',
                 'created_at': '2025-11-22T12:00:02Z', 'tool_calls': [{'name': 'read_file', 'args': {}}]},
                {'step_index': 3, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:03Z',
                 'content': f'[Message] timestamp=2025-11-22T12:00:03Z sender=system priority=MESSAGE_PRIORITY_HIGH content={agy_storage.WAKE_PING}'},
                {'step_index': 4, 'source': 'SYSTEM_SDK', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:04Z', 'content': '<USER_REQUEST>\nafter error\n</USER_REQUEST>'},
                {'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'INVALID',
                 'created_at': '2025-11-22T12:00:05Z', 'content': ''},
                {'step_index': 6, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:06Z',
                 'content': f'[Message] timestamp=2025-11-22T12:00:06Z sender={peer_uuid} priority=MESSAGE_PRIORITY_HIGH content=follow up from peer'},
                {'step_index': 7, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:07Z',
                 'content': '[Message] timestamp=2025-11-22T12:00:07Z sender=other-agent priority=MESSAGE_PRIORITY_HIGH content=not a uuid'},
            ]
            db_path.unlink(missing_ok=True)
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in peer_jsonl))
            jview = adapter.transcript_view(session)
            self.assertEqual(
                [(r.label, r.source, r.stop, r.ends_turn) for r in jview.rows],
                [
                    ('prompt', 'peer', None, False),
                    ('mid_turn', 'peer', None, False),
                    ('response', None, 'error', False),
                    ('injected', None, None, False),
                    ('prompt', 'plugin', None, False),
                    ('response', None, 'error', False),
                    ('prompt', 'peer', None, False),
                    ('injected', None, None, False),
                ],
            )
            self.assertEqual([t.id for t in core_transcripts.turns(self.root, agent_dir).turns], ['step-0', 'step-4', 'step-6'])

        with self.subTest('late log after written DB prepends DB prefix, flows turns, aliases DB positions, handles rewinds and missing-DB gap'):
            from multiverse.harnesses.agy import norm_provider as agy_norm_provider
            from multiverse.runtime import normalization as core_norm

            # Steps 0..7: turn 0 (0..1), turn 2 (2..5, left open across DB/log boundary by tool call at 3 so
            # SYSTEM_SDK steer at log step 4 stays mid_turn inside turn 2), turn 6 (6..7).
            written_steps = [
                mk_step(0, STEP.USER_INPUT, ('user_input', {'user_response': 'ask 0'}), source=SOURCE.USER_EXPLICIT),
                mk_step(1, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'reply 0'}), status=STATUS.DONE),
                mk_step(2, STEP.USER_INPUT, ('user_input', {'user_response': 'ask 1'}), source=SOURCE.USER_EXPLICIT),
                mk_step(3, STEP.PLANNER_RESPONSE, ('planner_response', {
                    'response': 'checking', 'tool_calls': [{'id': 'c-w3', 'name': 'read_file', 'arguments_json': '{}'}],
                }), status=STATUS.DONE),
                mk_step(4, STEP.USER_INPUT, ('user_input', {'user_response': 'steer across boundary'}), source=SOURCE.SYSTEM_SDK),
                mk_step(5, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'reply 1'}), status=STATUS.DONE),
                mk_step(6, STEP.USER_INPUT, ('user_input', {'user_response': 'ask 2'}), source=SOURCE.USER_EXPLICIT),
                mk_step(7, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'reply 2'}), status=STATUS.DONE),
            ]
            all_log = [
                {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:00Z', 'content': '<USER_REQUEST>\nask 0\n</USER_REQUEST>'},
                {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:01Z', 'content': 'reply 0'},
                {'step_index': 2, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:02Z', 'content': '<USER_REQUEST>\nask 1\n</USER_REQUEST>'},
                {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:03Z', 'content': 'checking',
                 'tool_calls': [{'name': 'read_file', 'args': {}}]},
                {'step_index': 4, 'source': 'SYSTEM_SDK', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:04Z', 'content': '<USER_REQUEST>\nsteer across boundary\n</USER_REQUEST>'},
                {'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:05Z', 'content': 'reply 1'},
                {'step_index': 6, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:06Z', 'content': '<USER_REQUEST>\nask 2\n</USER_REQUEST>'},
                {'step_index': 7, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:07Z', 'content': 'reply 2'},
            ]
            orig_meta = agy_db.TrajectoryMeta(f'traj-late-{conv}', conv)

            # 1. Cursor taken before any log existed continues seamlessly when either a late log or a whole log appears.
            full_path.unlink(missing_ok=True)
            db_path.write_bytes(agy_db.write_database(orig_meta, written_steps[:4]))
            before_row_cursor = core_transcripts.rows(self.root, agent_dir, limit=2).next
            before_turn_cursor = core_transcripts.turns(self.root, agent_dir, limit=1).next

            db_path.write_bytes(agy_db.write_database(orig_meta, written_steps))
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in all_log[4:]))
            late_view = adapter.transcript_view(session)
            self.assertIsNone(late_view.gap)
            self.assertEqual((late_view.rows[4].label, late_view.rows[4].source), ('mid_turn', 'plugin'))
            late_turns = core_transcripts.turns(self.root, agent_dir)
            norm_view = agy_norm_provider.view(session)
            self.assertEqual([t.id for t in late_turns.turns], ['step-0', 'step-2', 'step-6'])
            self.assertEqual(
                [t.id for t in late_turns.turns],
                [norm_view.rows[i].ref for i in norm_view.history if norm_view.rows[i].label in ('prompt', 'command')],
            )
            self.assertEqual(
                [r.ref for r in core_transcripts.rows(self.root, agent_dir, after=before_row_cursor).rows],
                ['step-2', 'step-3', 'step-4', 'step-5', 'step-6', 'step-7'],
            )
            self.assertEqual(
                [t.id for t in core_transcripts.turns(self.root, agent_dir, after=before_turn_cursor).turns],
                ['step-2', 'step-6'],
            )
            # Mixed bodies() across DB-prefix and log rows works, survives log growth, and rejects stale DB prefix.
            mixed = adapter.transcript_bodies(session, late_view, [0, 3, 4, 6], max_bytes=1 << 20)
            self.assertEqual(
                [mixed[0]['content'], mixed[1]['tool_calls'][0]['id'], mixed[2]['step_index'], mixed[3]['step_index']],
                ['ask 0', 'c-w3', 4, 6],
            )
            extra_row = {'step_index': 8, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                         'created_at': '2025-11-22T12:00:08Z', 'content': '<USER_REQUEST>\nappended\n</USER_REQUEST>'}
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in [*all_log[4:], extra_row]))
            self.assertEqual(adapter.transcript_bodies(session, late_view, [0, 6], max_bytes=1 << 20)[0]['content'], 'ask 0')
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in all_log[4:]))
            edited_prefix = [mk_step(0, STEP.USER_INPUT, ('user_input', {'user_response': 'tampered'}), source=SOURCE.USER_EXPLICIT), *written_steps[1:]]
            db_path.write_bytes(agy_db.write_database(orig_meta, edited_prefix))
            with self.assertRaises(TranscriptRowsChanged):
                adapter.transcript_bodies(session, late_view, [0, 6], max_bytes=1 << 20)
            db_path.write_bytes(agy_db.write_database(orig_meta, written_steps))

            # 2. position_aliases: normalized_transcript -> transcript_turns works on both late log and whole log,
            #    and a DB-only cursor stays valid when a whole log appears.
            for label_mode, log_slice in (('late', all_log[4:]), ('whole', all_log)):
                full_path.write_text(''.join(json.dumps(r) + '\n' for r in log_slice))
                norm_page = core_norm.read_normalized(self.root, agent_dir, limit=1, max_bytes=1 << 20)
                self.assertEqual(
                    [t.id for t in core_transcripts.turns(self.root, agent_dir, after=norm_page.next).turns],
                    ['step-2', 'step-6'],
                    label_mode,
                )
            self.assertEqual(
                [t.id for t in core_transcripts.turns(self.root, agent_dir, after=before_turn_cursor).turns],
                ['step-2', 'step-6'],
            )

            # 3. Rewind into the written part: idle rewind drops log lines off history and serves DB prefix;
            #    appending a new turn shrinks the DB prefix and keeps old cursors working or diverging with resume.
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in all_log[4:]))
            before_rw_turn = core_transcripts.turns(self.root, agent_dir, limit=1).next  # at step-1 (traj orig)
            old_end_cursor = core_transcripts.turns(self.root, agent_dir).next           # at log step-7
            parent_ref = agy_proto.CortexTrajectoryReference.build(
                trajectory_id=orig_meta.trajectory_id, step_index=1,
                reference_type=int(agy_proto.CortexTrajectoryReferenceType.PRUNE),
                conversation_id=conv,
            ).to_bytes()
            rw_meta = agy_db.TrajectoryMeta(f'traj-late-rw-{conv}', conv)
            db_path.write_bytes(agy_db.write_database(rw_meta, written_steps[:2], parent_references=[agy_db.IndexedBlob(0, parent_ref)]))
            idle_rw_turns = core_transcripts.turns(self.root, agent_dir)
            self.assertEqual([t.id for t in idle_rw_turns.turns], ['step-0'])
            self.assertEqual(core_transcripts.turns(self.root, agent_dir, after=before_rw_turn).turns, ())

            # Lagging log past a rewind discards replaced lines whose DB type/time changed and does not alias them.
            lag_steps = [
                *written_steps[:2],
                mk_step(2, STEP.USER_INPUT, ('user_input', {'user_response': 'new 2'}), source=SOURCE.USER_EXPLICIT, ts=1763812818),
                mk_step(3, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'new 3'}), status=STATUS.DONE, ts=1763812818),
            ]
            db_path.write_bytes(agy_db.write_database(rw_meta, lag_steps, parent_references=[agy_db.IndexedBlob(0, parent_ref)]))
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in all_log[:4]))
            lag_view = adapter.transcript_view(session)
            lag_norm = agy_norm_provider.view(session)
            lag_alias_set = {pos for pos, _ in lag_view.position_aliases}
            self.assertIn(lag_norm.rows[1].position, lag_alias_set)
            self.assertNotIn(lag_norm.rows[2].position, lag_alias_set)
            self.assertEqual([r.ref for r in lag_view.rows], ['step-0', 'step-1', None, None])

            # Lagging late log after rewinding into the written part (log 2, 3, 0 while DB has new 0, 1, 2, 3):
            # old log lines 2 and 3 are discarded by type/time mismatch, so only new step-0 survives with no duplicate.
            full_rw_steps = [
                mk_step(0, STEP.USER_INPUT, ('user_input', {'user_response': 'fresh 0'}), source=SOURCE.USER_EXPLICIT, ts=1763812830),
                mk_step(1, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'fresh 1'}), status=STATUS.DONE, ts=1763812830),
                mk_step(2, STEP.USER_INPUT, ('user_input', {'user_response': 'fresh 2'}), source=SOURCE.USER_EXPLICIT, ts=1763812830),
                mk_step(3, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'fresh 3'}), status=STATUS.DONE, ts=1763812830),
            ]
            db_path.write_bytes(agy_db.write_database(
                agy_db.TrajectoryMeta(f'traj-full-rw-{conv}', conv), full_rw_steps,
                parent_references=[agy_db.IndexedBlob(0, parent_ref)],
            ))
            lag_back_log = [
                all_log[2],
                all_log[3],
                {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:30Z', 'content': '<USER_REQUEST>\nfresh 0\n</USER_REQUEST>'},
            ]
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in lag_back_log))
            lag_back_view = adapter.transcript_view(session)
            self.assertEqual([r.ref for r in lag_back_view.rows], [None, None, 'step-0'])
            self.assertEqual(lag_back_view.history, (2,))
            self.assertEqual([t.id for t in core_transcripts.turns(self.root, agent_dir).turns], ['step-0'])
            # Rewind into the written part followed by parallel tool results logged out of order (3 then 2):
            # step 0 < log's lowest (2) starts a new branch immediately so the later step 2 does not discard step 3.
            par_rw_steps = [
                mk_step(0, STEP.USER_INPUT, ('user_input', {'user_response': 'fresh 0'}), source=SOURCE.USER_EXPLICIT, ts=1763812830),
                mk_step(1, STEP.PLANNER_RESPONSE, ('planner_response', {
                    'tool_calls': [{'id': 'c2', 'name': 'read_file'}, {'id': 'c3', 'name': 'read_file'}],
                }), status=STATUS.DONE, ts=1763812830),
                mk_step(2, STEP.GENERIC, ('generic', {'result': {'result': 'r2'}}), status=STATUS.DONE,
                        ts=1763812830, tool_call={'id': 'c2', 'name': 'read_file'}),
                mk_step(3, STEP.GENERIC, ('generic', {'result': {'result': 'r3'}}), status=STATUS.DONE,
                        ts=1763812830, tool_call={'id': 'c3', 'name': 'read_file'}),
            ]
            par_rw_log = [
                all_log[2],
                all_log[3],
                {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:30Z', 'content': '<USER_REQUEST>\nfresh 0\n</USER_REQUEST>'},
                {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:31Z', 'tool_calls': [{'name': 'read_file', 'args': {}}, {'name': 'read_file', 'args': {}}]},
                {'step_index': 3, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:33Z', 'content': 'r3'},
                {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:32Z', 'content': 'r2'},
            ]
            db_path.write_bytes(agy_db.write_database(
                agy_db.TrajectoryMeta(f'traj-par-rw-{conv}', conv), par_rw_steps,
                parent_references=[agy_db.IndexedBlob(0, parent_ref)],
            ))
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in par_rw_log))
            par_rw_view = adapter.transcript_view(session)
            self.assertEqual([r.ref for r in par_rw_view.rows], [None, None, 'step-0', 'step-1', 'step-3', 'step-2'])
            self.assertEqual(par_rw_view.history, (2, 3, 4, 5))

            # DB-only (no log) pre-rewind cursor stays valid after rewinding via _view_from_db's parent aliases.
            full_path.unlink(missing_ok=True)
            db_path.write_bytes(agy_db.write_database(orig_meta, written_steps[:4]))
            db_only_pre_rw = core_transcripts.turns(self.root, agent_dir, limit=1).next
            db_path.write_bytes(agy_db.write_database(rw_meta, lag_steps, parent_references=[agy_db.IndexedBlob(0, parent_ref)]))
            self.assertEqual(
                [t.id for t in core_transcripts.turns(self.root, agent_dir, after=db_only_pre_rw).turns],
                ['step-2'],
            )

            # One unparseable parent_references protobuf degrades cleanly on JSONL while failing closed on .db-only.
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in all_log[:2]))
            db_path.write_bytes(agy_db.write_database(
                orig_meta, written_steps[:2], parent_references=[agy_db.IndexedBlob(0, b'\x0b\x01')],
            ))
            badref_view = adapter.transcript_view(session)
            self.assertEqual((badref_view.source.state, badref_view.source.format), ('supported', 'agy-jsonl'))
            self.assertTrue(badref_view.source.reason)
            self.assertEqual([t.id for t in core_transcripts.turns(self.root, agent_dir).turns], ['step-0'])
            full_path.unlink()
            self.assertEqual(adapter.transcript_view(session).source.state, 'error')

            # Lagging log after rewind into the late-log part (single rewind and two rewinds in a row before the log
            # catches up): DB steps past the earliest rewind's cut go AFTER discarded log lines so a follower at a
            # discarded line never misses replacement turns, and suffix bodies() survives concurrent DB growth.
            late_u7_log = [
                {'step_index': 4, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:04Z', 'content': '<USER_REQUEST>\nu7\n</USER_REQUEST>'},
                {'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:05Z', 'content': 'r7'},
            ]
            u7_steps = [
                *written_steps[:3],
                mk_step(3, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'r3'}), status=STATUS.DONE),
                mk_step(4, STEP.USER_INPUT, ('user_input', {'user_response': 'u7'}), source=SOURCE.USER_EXPLICIT),
                mk_step(5, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'r7'}), status=STATUS.DONE),
            ]
            db_path.write_bytes(agy_db.write_database(orig_meta, u7_steps))
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in late_u7_log))
            u7_cursor = core_transcripts.turns(self.root, agent_dir).next
            parent_cut3 = agy_proto.CortexTrajectoryReference.build(
                trajectory_id=orig_meta.trajectory_id, step_index=3,
                reference_type=int(agy_proto.CortexTrajectoryReferenceType.PRUNE),
                conversation_id=conv,
            ).to_bytes()
            u11_steps = [
                *u7_steps[:4],
                mk_step(4, STEP.USER_INPUT, ('user_input', {'user_response': 'u11'}), source=SOURCE.USER_EXPLICIT, ts=1763812836),
                mk_step(5, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'r11'}), status=STATUS.DONE, ts=1763812836),
            ]
            u11_meta = agy_db.TrajectoryMeta(f'traj-u11-{conv}', conv)
            db_path.write_bytes(agy_db.write_database(u11_meta, u11_steps, parent_references=[agy_db.IndexedBlob(0, parent_cut3)]))
            u11_view = adapter.transcript_view(session)
            self.assertEqual([r.ref for r in u11_view.rows], ['step-0', 'step-1', 'step-2', 'step-3', None, None, 'step-4', 'step-5'])
            self.assertEqual(u11_view.history, (0, 1, 2, 3, 6, 7))
            with self.assertRaises(core_transcripts.Changed) as u11_div:
                core_transcripts.turns(self.root, agent_dir, after=u7_cursor)
            self.assertEqual(u11_div.exception.reason, 'diverged')
            self.assertIsNotNone(u11_div.exception.resume)
            self.assertEqual(
                [(t.id, t.preview) for t in core_transcripts.turns(self.root, agent_dir, after=u11_div.exception.resume).turns],
                [('step-4', 'u11')],
            )
            # Suffix bodies() still works after concurrent DB growth (skipping middle discarded log rows).
            u11_grown = [*u11_steps, mk_step(6, STEP.USER_INPUT, ('user_input', {'user_response': 'u13'}), source=SOURCE.USER_EXPLICIT, ts=1763812836)]
            db_path.write_bytes(agy_db.write_database(u11_meta, u11_grown, parent_references=[agy_db.IndexedBlob(0, parent_cut3)]))
            self.assertEqual(adapter.transcript_bodies(session, u11_view, [6], max_bytes=1 << 20)[0]['content'], 'u11')
            # Two rewinds in a row before the log catches up (cut 1 then cut 3): the earliest rewind's cut (1)
            # puts both replacement turns (step-2 and step-4) after the stale log lines so u7_cursor gets both.
            parent_cut3_mid = agy_proto.CortexTrajectoryReference.build(
                trajectory_id=f'traj-mid-{conv}', step_index=3,
                reference_type=int(agy_proto.CortexTrajectoryReferenceType.PRUNE),
                conversation_id=conv,
            ).to_bytes()
            two_rw_steps = [
                *u7_steps[:2],
                mk_step(2, STEP.USER_INPUT, ('user_input', {'user_response': 'deep 2'}), source=SOURCE.USER_EXPLICIT, ts=1763812848),
                mk_step(3, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'deep 3'}), status=STATUS.DONE, ts=1763812848),
                mk_step(4, STEP.USER_INPUT, ('user_input', {'user_response': 'u15'}), source=SOURCE.USER_EXPLICIT, ts=1763812856),
                mk_step(5, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'r15'}), status=STATUS.DONE, ts=1763812856),
            ]
            db_path.write_bytes(agy_db.write_database(
                agy_db.TrajectoryMeta(f'traj-two-rw-{conv}', conv), two_rw_steps,
                parent_references=[agy_db.IndexedBlob(0, parent_ref), agy_db.IndexedBlob(1, parent_cut3_mid)],
            ))
            two_rw_view = adapter.transcript_view(session)
            self.assertEqual([r.ref for r in two_rw_view.rows], ['step-0', 'step-1', None, None, 'step-2', 'step-3', 'step-4', 'step-5'])
            self.assertEqual(two_rw_view.history, (0, 1, 4, 5, 6, 7))
            with self.assertRaises(core_transcripts.Changed) as two_rw_div:
                core_transcripts.turns(self.root, agent_dir, after=u7_cursor)
            self.assertEqual(two_rw_div.exception.reason, 'diverged')
            self.assertIsNotNone(two_rw_div.exception.resume)
            self.assertEqual(
                [(t.id, t.preview) for t in core_transcripts.turns(self.root, agent_dir, after=two_rw_div.exception.resume).turns],
                [('step-2', 'deep 2'), ('step-4', 'u15')],
            )
            # Restore rw_meta / lag_steps for the post-rewind append check below.
            db_path.write_bytes(agy_db.write_database(rw_meta, lag_steps, parent_references=[agy_db.IndexedBlob(0, parent_ref)]))

            # New turn appended to the late log shrinks DB prefix to 0..1 and diverges old_end_cursor cleanly to step-2.
            new_log = [
                {'step_index': 2, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:20Z', 'content': '<USER_REQUEST>\nnew 2\n</USER_REQUEST>'},
                {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2025-11-22T12:00:21Z', 'content': 'new 3'},
            ]
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in [*all_log[4:], *new_log]))
            after_rw_turns = core_transcripts.turns(self.root, agent_dir)
            self.assertEqual([t.id for t in after_rw_turns.turns], ['step-0', 'step-2'])
            self.assertEqual(
                [t.id for t in core_transcripts.turns(self.root, agent_dir, after=before_rw_turn).turns],
                ['step-2'],
            )
            with self.assertRaises(core_transcripts.Changed) as diverged:
                core_transcripts.turns(self.root, agent_dir, after=old_end_cursor)
            self.assertEqual(diverged.exception.reason, 'diverged')
            self.assertIsNotNone(diverged.exception.resume)
            self.assertEqual(
                [t.id for t in core_transcripts.turns(self.root, agent_dir, after=diverged.exception.resume).turns],
                ['step-2'],
            )

            # 4. Without a readable .db, the view starts at the log's first line and gap names the step before it.
            full_path.write_text(''.join(json.dumps(r) + '\n' for r in all_log[4:]))
            db_path.unlink(missing_ok=True)
            gap_turns = core_transcripts.turns(self.root, agent_dir)
            self.assertEqual((gap_turns.gap, [t.id for t in gap_turns.turns]), ('step-3', ['step-4', 'step-6']))
            db_path.write_bytes(agy_db.write_database(orig_meta, written_steps))
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute('PRAGMA user_version = 2')
                conn.commit()
            finally:
                conn.close()
            degraded_turns = core_transcripts.turns(self.root, agent_dir)
            self.assertEqual((degraded_turns.gap, [t.id for t in degraded_turns.turns]), ('step-3', ['step-4', 'step-6']))
            self.assertTrue(adapter.transcript_view(session).source.reason)

    def test_append_only_rewind_discards_old_branch_from_history_enrichment_and_turns(self):
        """Real Antigravity /rewind leaves transcript_full.jsonl untouched and appends reused step numbers on the next
        prompt; without filtering discarded lines off history and clearing their refs, transcript_turns keeps discarded
        turns or skips new ones, turn events collide, and parallel tools logged out of order must never be mistaken
        for a rewind."""
        import sqlite3
        from multiverse.harnesses.agy import db as agy_db, proto as agy_proto
        from multiverse.harnesses.types import TurnEnded, TurnStarted
        from multiverse.runtime import transcripts as core_transcripts

        STEP = agy_proto.CortexStepType
        STATUS = agy_proto.CortexStepStatus
        SOURCE = agy_proto.CortexStepSource

        def mk_step(idx, step_type, payload_entry, *, status=STATUS.DONE, source=SOURCE.MODEL,
                    sec=None, tool_call=None, task_details=None):
            meta = {'source': int(source), 'created_at': {'seconds': 1797120000 + (idx if sec is None else sec), 'nanos': 0}}
            if tool_call is not None:
                meta['tool_call'] = tool_call
            body = {'type': int(step_type), 'status': int(status), 'metadata': meta, payload_entry[0]: payload_entry[1]}
            if task_details is not None:
                body['task_details'] = task_details
            return agy_db.StepRow.from_step(idx, agy_proto.CortexStep.build(**body))

        def urow(idx, text, sec):
            return {'step_index': idx, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                    'created_at': f'2026-12-13T00:00:{sec:02d}Z', 'content': f'<USER_REQUEST>\n{text}\n</USER_REQUEST>'}

        def prow(idx, text, sec, *, tool_calls=None):
            doc = {'step_index': idx, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                   'created_at': f'2026-12-13T00:00:{sec:02d}Z', 'content': text}
            if tool_calls is not None:
                doc['tool_calls'] = tool_calls
            return doc

        agent_id, launch_id, conv = str(uuid4()), str(uuid4()), str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        agent_dir.mkdir(parents=True)
        home = agy_storage.agy_home()
        real_home = os.path.realpath(home)
        db_path = home / 'conversations' / f'{conv}.db'
        db_path.parent.mkdir(parents=True, exist_ok=True)
        logs = home / 'brain' / conv / '.system_generated' / 'logs'
        logs.mkdir(parents=True, exist_ok=True)
        full_path = logs / 'transcript_full.jsonl'

        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'rewinder', 'harness': 'agy', 'workspace': str(self.work),
            'universe_id': read(self.root / 'universe.json')['id'], 'native_session_provider': 'agy',
            'native_session_id': conv, 'native_session_home': real_home,
        })
        write(agent_dir / 'runtime.json', {'launch_id': launch_id, 'state': 'running', 'status': 'idle'})
        adapter = AgyAdapter.configured('agy', {})
        session = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        meta = agy_db.TrajectoryMeta(f'traj-{conv}', conv)

        # 1. Six lines (3 turns), save cursors at old end (step-5); rewind to step-1 in .db BEFORE next prompt,
        #    then append three new prompts reusing step-2..step-7.
        initial = [
            urow(0, 'keep-0', 0), prow(1, 'r0', 1),
            urow(2, 'old-1', 2), prow(3, 'old-r1', 3),
            urow(4, 'old-2', 4), prow(5, 'old-r2', 5),
        ]
        full_path.write_text(''.join(json.dumps(r) + '\n' for r in initial))
        db_path.write_bytes(agy_db.write_database(meta, [
            mk_step(0, STEP.USER_INPUT, ('user_input', {'user_response': 'keep-0'}), source=SOURCE.USER_EXPLICIT),
            mk_step(1, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'r0'})),
            mk_step(2, STEP.USER_INPUT, ('user_input', {'user_response': 'old-1'}), source=SOURCE.USER_EXPLICIT),
            mk_step(3, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'old-r1'})),
            mk_step(4, STEP.USER_INPUT, ('user_input', {'user_response': 'old-2'}), source=SOURCE.USER_EXPLICIT),
            mk_step(5, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'old-r2'})),
        ]))
        old_view = adapter.transcript_view(session)
        old_turns_cur = core_transcripts.turns(self.root, agent_dir).next
        old_rows_cur = core_transcripts.rows(self.root, agent_dir, history=True).next
        old_end_cur = core_transcripts.info(self.root, agent_dir).end
        self.assertEqual(old_view.history_version, 0)

        # Immediately after /rewind (before the next prompt): JSONL is unchanged; .db holds the cut and parent_references.
        parent_ref = [agy_db.IndexedBlob(0, b'\x10\x01')]
        db_path.write_bytes(agy_db.write_database(
            agy_db.TrajectoryMeta(f'traj-rw1-{conv}', conv),
            [
                mk_step(0, STEP.USER_INPUT, ('user_input', {'user_response': 'keep-0'}), source=SOURCE.USER_EXPLICIT),
                mk_step(1, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'r0'})),
            ],
            parent_references=parent_ref,
        ))
        cut_view = adapter.transcript_view(session)
        self.assertEqual((cut_view.history, cut_view.history_version), ((0, 1), 1))
        self.assertEqual([r.ref for r in cut_view.rows], ['step-0', 'step-1', None, None, None, None])
        self.assertEqual([r.position for r in cut_view.rows], [r.position for r in old_view.rows])
        self.assertEqual([t.id for t in core_transcripts.turns(self.root, agent_dir).turns], ['step-0'])
        # A fresh info().end minted right after the idle rewind (raw tail already off history) does not diverge
        # on the unchanged view, and advances cleanly onto the three new turns once appended.
        fresh_cut_end = core_transcripts.info(self.root, agent_dir).end
        self.assertEqual(core_transcripts.turns(self.root, agent_dir, after=fresh_cut_end).turns, ())
        self.assertEqual(core_transcripts.rows(self.root, agent_dir, after=fresh_cut_end, history=True).rows, ())
        self.assertEqual(core_transcripts.rows(self.root, agent_dir, after=fresh_cut_end, history=False).rows, ())

        # Append three new prompts (reusing step-2..step-7) to the same JSONL file.
        replacement = [
            urow(2, 'new-1', 10), prow(3, 'new-r1', 11),
            urow(4, 'new-2', 12), prow(5, 'new-r2', 13),
            urow(6, 'new-3', 14), prow(7, 'new-r3', 15),
        ]
        with full_path.open('a') as handle:
            for row in replacement:
                handle.write(json.dumps(row) + '\n')
        db_path.write_bytes(agy_db.write_database(
            agy_db.TrajectoryMeta(f'traj-rw1-{conv}', conv),
            [
                mk_step(0, STEP.USER_INPUT, ('user_input', {'user_response': 'keep-0'}), source=SOURCE.USER_EXPLICIT),
                mk_step(1, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'r0'})),
                mk_step(2, STEP.USER_INPUT, ('user_input', {'user_response': 'new-1'}), source=SOURCE.USER_EXPLICIT, sec=10),
                mk_step(3, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'new-r1'}), sec=11),
                mk_step(4, STEP.USER_INPUT, ('user_input', {'user_response': 'new-2'}), source=SOURCE.USER_EXPLICIT, sec=12),
                mk_step(5, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'new-r2'}), sec=13),
                mk_step(6, STEP.USER_INPUT, ('user_input', {'user_response': 'new-3'}), source=SOURCE.USER_EXPLICIT, sec=14),
                mk_step(7, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'new-r3'}), sec=15),
            ],
            parent_references=parent_ref,
        ))
        before_conv_files = {p.name: p.read_bytes() for p in (home / 'conversations').iterdir()}
        after_view = adapter.transcript_view(session)
        self.assertEqual((after_view.history, after_view.history_version), ((0, 1, 6, 7, 8, 9, 10, 11), 1))
        self.assertEqual([r.position for r in after_view.rows[:6]], [r.position for r in old_view.rows])
        self.assertEqual([r.ref for r in after_view.rows[:6]], ['step-0', 'step-1', None, None, None, None])
        self.assertEqual([r.ref for r in after_view.rows[6:]], ['step-2', 'step-3', 'step-4', 'step-5', 'step-6', 'step-7'])
        all_turns = core_transcripts.turns(self.root, agent_dir).turns
        self.assertEqual([(t.id, t.preview) for t in all_turns],
                         [('step-0', 'keep-0'), ('step-2', 'new-1'), ('step-4', 'new-2'), ('step-6', 'new-3')])
        raw_page = core_transcripts.rows(self.root, agent_dir, history=False)
        self.assertEqual([r.abandoned for r in raw_page.rows], [False, False, True, True, True, True] + [False] * 6)
        for cursor in (old_turns_cur, old_rows_cur, old_end_cur):
            with self.assertRaises(core_transcripts.Changed) as div:
                core_transcripts.turns(self.root, agent_dir, after=cursor)
            self.assertEqual(div.exception.reason, 'diverged')
            resumed_turns = core_transcripts.turns(self.root, agent_dir, after=div.exception.resume).turns
            self.assertEqual([(t.id, t.preview) for t in resumed_turns],
                             [('step-2', 'new-1'), ('step-4', 'new-2'), ('step-6', 'new-3')])
            resumed_rows = core_transcripts.rows(self.root, agent_dir, after=div.exception.resume, history=True).rows
            self.assertEqual([r.ref for r in resumed_rows], ['step-2', 'step-3', 'step-4', 'step-5', 'step-6', 'step-7'])
        self.assertEqual([(t.id, t.preview) for t in core_transcripts.turns(self.root, agent_dir, after=fresh_cut_end).turns],
                         [('step-2', 'new-1'), ('step-4', 'new-2'), ('step-6', 'new-3')])
        self.assertEqual([r.ref for r in core_transcripts.rows(self.root, agent_dir, after=fresh_cut_end, history=False).rows],
                         ['step-2', 'step-3', 'step-4', 'step-5', 'step-6', 'step-7'])
        # Second rewind bumps history_version to 2 and still works when .db has an unknown user_version.
        with full_path.open('a') as handle:
            handle.write(json.dumps(urow(4, 'newer-2', 20)) + '\n' + json.dumps(prow(5, 'newer-r2', 21)) + '\n')
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute('PRAGMA user_version = 2')
            conn.commit()
        finally:
            conn.close()
        rw2_view = adapter.transcript_view(session)
        self.assertEqual((rw2_view.history, rw2_view.history_version), ((0, 1, 6, 7, 12, 13), 2))
        self.assertEqual([t.preview for t in core_transcripts.turns(self.root, agent_dir).turns],
                         ['keep-0', 'new-1', 'newer-2'])

        # 2. DB enrichment, context_from, turn events, and mid-turn continuation use only history rows.
        mt_rows = [
            urow(0, 'work', 0),
            prow(1, '', 1, tool_calls=[{'name': 'run_command', 'args': {}}]),
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING',
             'created_at': '2026-12-13T00:00:02Z', 'content': 'old-bg-placeholder'},
            {'step_index': 3, 'source': 'SYSTEM', 'type': 'CHECKPOINT', 'status': 'DONE',
             'created_at': '2026-12-13T00:00:03Z', 'content': 'discarded checkpoint'},
        ]
        full_path.write_text(''.join(json.dumps(r) + '\n' for r in mt_rows))
        db_path.write_bytes(agy_db.write_database(meta, [
            mk_step(0, STEP.USER_INPUT, ('user_input', {'user_response': 'work'}), source=SOURCE.USER_EXPLICIT),
            mk_step(1, STEP.PLANNER_RESPONSE, ('planner_response', {'tool_calls': [{'id': 'c-old', 'name': 'run_command'}]})),
            mk_step(2, STEP.GENERIC, ('generic', {'result': {'result': 'still running'}}), status=STATUS.RUNNING,
                    tool_call={'id': 'c-old', 'name': 'run_command'}, task_details={'id': f'{conv}/task-old'}),
            mk_step(3, STEP.CHECKPOINT, ('checkpoint', {'session_summary': 'discarded checkpoint'}), source=SOURCE.SYSTEM),
        ]))
        mt_cur = core_transcripts.turns(self.root, agent_dir).next
        mt_end = core_transcripts.info(self.root, agent_dir).end
        with full_path.open('a') as handle:
            handle.write(json.dumps({
                'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING',
                'created_at': '2026-12-13T00:00:10Z', 'content': 'new-bg-placeholder',
            }) + '\n')
            handle.write(json.dumps(prow(3, 'finished now', 11)) + '\n')
        db_path.write_bytes(agy_db.write_database(
            agy_db.TrajectoryMeta(f'traj-mt-{conv}', conv),
            [
                mk_step(0, STEP.USER_INPUT, ('user_input', {'user_response': 'work'}), source=SOURCE.USER_EXPLICIT),
                mk_step(1, STEP.PLANNER_RESPONSE, ('planner_response', {'tool_calls': [{'id': 'c-new', 'name': 'run_command'}]})),
                mk_step(2, STEP.GENERIC, ('generic', {'result': {'result': 'NEW_FINAL_OUTPUT'}}), status=STATUS.DONE,
                        sec=10, tool_call={'id': 'c-new', 'name': 'run_command'}, task_details={'id': f'{conv}/task-new'}),
                mk_step(3, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'finished now'}), sec=11),
            ],
            parent_references=parent_ref,
        ))
        mt_view = adapter.transcript_view(session)
        self.assertEqual((mt_view.history, mt_view.context_from, mt_view.history_version), ((0, 1, 4, 5), 0, 1))
        self.assertIsNone(mt_view.rows[2].call_id)
        self.assertIsNone(mt_view.rows[2].ref)
        self.assertEqual((mt_view.rows[4].ref, mt_view.rows[4].call_id), ('step-2', 'c-new'))
        mt_bodies = adapter.transcript_bodies(session, mt_view, [2, 4], max_bytes=1 << 20)
        self.assertEqual((mt_bodies[0]['status'], mt_bodies[0]['content']), ('RUNNING', 'old-bg-placeholder'))
        self.assertNotIn('call_id', mt_bodies[0])
        self.assertEqual((mt_bodies[1]['status'], mt_bodies[1]['content'], mt_bodies[1]['call_id']),
                         ('DONE', 'NEW_FINAL_OUTPUT', 'c-new'))
        proj_start = adapter.project_turn_event(session, mt_view, TurnStarted(turn='step-0', ref='step-0', kind='prompt', source='person'))
        proj_end = adapter.project_turn_event(session, mt_view, TurnEnded(turn='step-0', ref='end:1', kind='prompt', state='finished'))
        self.assertEqual((proj_start.row_position, proj_end.row_position), (mt_view.rows[0].position, mt_view.rows[5].position))
        for cursor in (mt_cur, mt_end):
            with self.assertRaises(core_transcripts.Changed) as mt_div:
                core_transcripts.turns(self.root, agent_dir, after=cursor)
            self.assertEqual(mt_div.exception.reason, 'diverged')
            self.assertEqual([t.id for t in core_transcripts.turns(self.root, agent_dir, after=mt_div.exception.resume).turns],
                             ['step-0'])
            self.assertEqual([r.ref for r in core_transcripts.rows(self.root, agent_dir, after=mt_div.exception.resume, history=True).rows],
                             ['step-0', 'step-1', 'step-2', 'step-3'])

        # 3. Parallel tools logged out of order (step 301 then step 300, no repeated step_index) are NOT a rewind.
        par_rows = [
            prow(299, '', 0, tool_calls=[{'name': 'read_file', 'args': {}}, {'name': 'read_file', 'args': {}}]),
            {'step_index': 301, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'INVALID',
             'created_at': '2026-12-13T00:00:02Z', 'content': 'bad'},
            {'step_index': 300, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
             'created_at': '2026-12-13T00:00:01Z', 'content': 'ok'},
            prow(302, 'done', 3),
        ]
        full_path.write_text(''.join(json.dumps(r) + '\n' for r in par_rows))
        db_path.write_bytes(agy_db.write_database(meta, [
            mk_step(299, STEP.PLANNER_RESPONSE, ('planner_response', {'tool_calls': [{'id': 'c300', 'name': 'read_file'}, {'id': 'c301', 'name': 'read_file'}]})),
            mk_step(300, STEP.GENERIC, ('generic', {'result': {'result': 'ok'}}), status=STATUS.DONE, tool_call={'id': 'c300', 'name': 'read_file'}),
            mk_step(301, STEP.GENERIC, ('generic', {'result': {'result': 'bad'}}), status=STATUS.INVALID, tool_call={'id': 'c301', 'name': 'read_file'}),
            mk_step(302, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'done'})),
        ]))
        par_before = {p.name: p.read_bytes() for p in (home / 'conversations').iterdir()}
        par_view = adapter.transcript_view(session)
        self.assertEqual((par_view.history, par_view.history_version), ((0, 1, 2, 3), 0))
        self.assertEqual([r.ref for r in par_view.rows], ['step-299', 'step-301', 'step-300', 'step-302'])
        self.assertEqual((par_view.rows[1].call_id, par_view.rows[2].call_id), ('c301', 'c300'))
        self.assertEqual({p.name: p.read_bytes() for p in (home / 'conversations').iterdir()}, par_before)
        self.assertIn(f'{conv}.db', before_conv_files)

        # 4. A discarded turn left open at the rewind cut must not leak turn_open into surviving rows after it.
        open_cut_rows = [
            urow(0, 'closed-0', 0),
            prow(1, 'reply-0', 1),
            urow(2, 'discarded-open-turn', 2),
            {'step_index': 2, 'source': 'SYSTEM_SDK', 'type': 'USER_INPUT', 'status': 'DONE',
             'created_at': '2026-12-13T00:00:10Z', 'content': '<USER_REQUEST>\ninjected-new\n</USER_REQUEST>'},
            prow(3, 'reply-new', 11),
        ]
        full_path.write_text(''.join(json.dumps(r) + '\n' for r in open_cut_rows))
        db_path.write_bytes(agy_db.write_database(meta, [
            mk_step(0, STEP.USER_INPUT, ('user_input', {'user_response': 'closed-0'}), source=SOURCE.USER_EXPLICIT),
            mk_step(1, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'reply-0'})),
            mk_step(2, STEP.USER_INPUT, ('user_input', {'user_response': 'injected-new'}), source=SOURCE.SYSTEM_SDK, sec=10),
            mk_step(3, STEP.PLANNER_RESPONSE, ('planner_response', {'response': 'reply-new'}), sec=11),
        ], parent_references=parent_ref))
        open_cut_view = adapter.transcript_view(session)
        self.assertEqual((open_cut_view.rows[3].label, open_cut_view.rows[3].source), ('prompt', 'plugin'))
        self.assertEqual([t.id for t in core_transcripts.turns(self.root, agent_dir).turns], ['step-0', 'step-2'])

    def test_a_repeated_pre_invocation_names_its_injected_rows_after_the_first_calls(self):
        """agy repeats PreInvocation(0) at the same initialNumSteps while a woken turn is open (as when it attaches a
        server-restart notice); a steer the second call injects must name its own row, since a wrong one is never
        noticed: the join resolves, to the first call's message."""
        agent_id, launch_id, conv = str(uuid4()), str(uuid4()), str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        (agent_dir / 'launches' / launch_id).mkdir(parents=True)
        home = os.path.realpath(self._create_saved_conversation(conv))
        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'repeat', 'harness': 'agy', 'workspace': str(self.work),
            'native_session_provider': 'agy', 'native_session_id': conv, 'native_session_home': home,
        })
        write(agent_dir / 'runtime.json', {
            'launch_id': launch_id, 'state': 'running', 'status': 'idle', 'session_generation': 1,
            'native_bridge': BRIDGE,
        })
        launch_files.write_request(agent_dir, launch_id, {'expected_native_id': None})
        logs = Path(home) / 'brain' / conv / '.system_generated' / 'logs'
        logs.mkdir(parents=True, exist_ok=True)
        log = logs / 'transcript_full.jsonl'

        def append(*rows):
            with log.open('a') as handle:
                for row in rows:
                    handle.write(json.dumps({'status': 'DONE', 'created_at': '2026-11-27T10:00:00Z', **row}) + '\n')

        def queue(text, mode):
            message_id = str(uuid4())
            agy_bridge.write_receipt(agent_dir, message_id, launch_id=launch_id, native_id=conv,
                                     route='hook-user-input', submitted_at=now(),
                                     text_sha256=agy_storage.message_hash(text))
            agy_bridge.enqueue_message(agent_dir, launch_id, message_id, conv, text, mode=mode)
            return message_id

        def injected(step, text):
            return {'step_index': step, 'type': 'USER_INPUT', 'source': 'SYSTEM_SDK',
                    'content': f'<USER_REQUEST>\n{text}\n</USER_REQUEST>'}

        def system(step, content):
            return {'step_index': step, 'type': 'SYSTEM_MESSAGE', 'source': 'SYSTEM',
                    'content': f'<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-27T10:00:00Z sender=system {content}\n'
                               '</SYSTEM_MESSAGE>'}

        append({'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT',
                'content': '<USER_REQUEST>\nfirst\n</USER_REQUEST>'},
               {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'content': 'done'})
        woken = queue('M', 'follow-up')
        self.assertEqual(agy_bridge.claim_if_idle_head(agent_dir, launch_id, woken, conv), 'claimed')
        started, texts = agy_bridge._on_turn_start(agent_dir, launch_id, conv, invocation_num=0, initial_num_steps=2)
        self.assertEqual(([edge.attempt for edge in started], texts), ([woken], ['M']))
        steer = queue('S', 'steer')
        append(injected(2, 'M'), system(3, f'priority=MESSAGE_PRIORITY_HIGH content={agy_bridge.WAKE_PING}'),
               system(4, 'priority=MESSAGE_PRIORITY_LOW content=[Notice] All your subagents and background tasks '
                         'have been stopped due to server restart.'))
        joined, texts = agy_bridge._on_turn_start(agent_dir, launch_id, conv, invocation_num=0, initial_num_steps=2)
        self.assertEqual(([(type(edge).__name__, edge.turn, edge.attempt) for edge in joined], texts),
                         ([('TurnJoined', started[0].turn, steer)], ['S']))
        append(injected(5, 'S'), {'step_index': 6, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'content': 'M, S'})
        adapter = AgyAdapter.configured('agy', {})
        session = SessionHandle(agent_id, 'agy', str(self.work), launch_id=launch_id, native_id=conv, home=home)
        view = adapter.transcript_view(session)
        refs = {row.position: row.ref for row in view.rows}
        self.assertEqual([refs.get(adapter.project_turn_event(session, view, edge).row_position)
                          for edge in (*started, *joined)], ['step-2', 'step-5'])

    def test_turn_events_from_hooks_and_esc_cancel(self):
        """Antigravity PreInvocation, PostInvocation continuations, Stop (finished, error), idle wakes and Esc-without-Stop
        idle transitions must
        publish ordered, transcript-resolved turn.started, turn.joined and turn.ended events (one per message, even when
        one hook reply injects several), including wake turns followed by
        Antigravity's low-priority server-restart notice, because a broken emission or projection leaves plugins
        blind to live Antigravity turns."""
        from multiverse.plugins import events as plugin_events
        from multiverse.runtime import prompt_events, transcripts as core_transcripts
        from multiverse.universe.mailbox import append_message, update_message

        agent_id, launch_id, conv1 = str(uuid4()), str(uuid4()), str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        launch_dir = agent_dir / 'launches' / launch_id
        launch_dir.mkdir(parents=True)
        home = self._create_saved_conversation(conv1)
        real_home = os.path.realpath(home)
        uni_id = read(self.root / 'universe.json')['id']
        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'turns', 'harness': 'agy', 'workspace': str(self.work),
            'universe_id': uni_id, 'native_session_provider': 'agy',
            'native_session_id': conv1, 'native_session_home': real_home,
        })
        write(agent_dir / 'runtime.json', {
            'launch_id': launch_id, 'state': 'running', 'status': 'idle', 'session_generation': 1,
            'native_bridge': BRIDGE,
        })
        launch_files.write_request(agent_dir, launch_id, {
            'argv': ['agy', '--prompt-interactive=first task'],
            'expected_native_id': None, 'task_launch': True,
        })
        logs = home / 'brain' / conv1 / '.system_generated' / 'logs'
        logs.mkdir(parents=True, exist_ok=True)
        full_path = logs / 'transcript_full.jsonl'
        env = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch_id}
        journal_path = agent_dir / 'prompts' / 'journal' / 'events.json'

        def append_rows(*rows):
            with full_path.open('a') as handle:
                for row in rows:
                    handle.write(json.dumps(row) + '\n')

        drained = []
        with patch.object(plugin_events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', return_value='retry') as journal_mock:

            def drain_all():
                batch = []
                def capture(_directory, row):
                    batch.append((row['kind'], row['data']))
                    return 'unsubscribed'
                journal_mock.side_effect = capture
                try:
                    for _ in range(16):
                        if not journal_path.exists() or not read(journal_path).get('pending'):
                            break
                        prompt_events.publish(agent_dir, resolve_turns=True)
                finally:
                    journal_mock.side_effect = None
                    journal_mock.return_value = 'retry'
                drained.extend(batch)
                return batch

            # 1. Initial task turn: PreInvocation(0, initialNumSteps=1) -> tool loop PreInvocation(1, 3) -> the
            #    turn-ending PostInvocation injects a queued mv2 follow-up and forces another invocation.
            append_rows(
                {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2026-11-24T10:00:00Z', 'content': '<USER_REQUEST>\nfirst task\n</USER_REQUEST>'},
            )
            agy_bridge.handle_hook('PreInvocation', {
                'conversationId': conv1, 'invocationNum': 0, 'initialNumSteps': 1,
            }, env=env)
            append_rows(
                {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:00:01Z', 'tool_calls': [{'name': 'run_command', 'args': {}}]},
                {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
                 'created_at': '2026-11-24T10:00:02Z', 'content': 'ok'},
            )
            # Mid-turn tool-loop PreInvocation must not emit a duplicate turn.started.
            agy_bridge.handle_hook('PreInvocation', {
                'conversationId': conv1, 'invocationNum': 1, 'initialNumSteps': 3,
            }, env=env)
            append_rows(
                {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:00:03Z', 'content': 'first done'},
            )
            # Queue an mv2 follow-up with a recorded mailbox attempt so turn 2 attributes source='mv2' + message ID.
            fu_msg = append_message(agent_dir, 'follow-up task', {'name': 'lead'}, 'follow-up', target_session=conv1)
            fu_id = fu_msg['id']
            update_message(agent_dir, fu_id, submission_state='accepted', delivery_method='native', attempts=[{
                'state': 'native_queued', 'mode': 'follow-up', 'message_id': fu_id,
                'native_session_id': conv1, 'launch_id': launch_id, 'at': now(),
            }])
            agy_bridge.write_receipt(agent_dir, fu_id, launch_id=launch_id, native_id=conv1, route='hook-user-input',
                                     submitted_at=now(), text_sha256=agy_storage.message_hash('follow-up task'))
            agy_bridge.enqueue_message(agent_dir, launch_id, fu_id, conv1, 'follow-up task')
            post1 = agy_bridge.handle_hook('PostInvocation', {'conversationId': conv1}, env=env)
            self.assertEqual(post1, inject('follow-up task'))
            b1 = drain_all()
            self.assertEqual([k for k, _ in b1], ['turn.started', 'agent.status', 'turn.ended'])
            self.assertTrue(b1[0][1]['resolved'])
            self.assertTrue(b1[0][1]['first_task'])
            self.assertEqual((b1[0][1]['source'], b1[0][1]['message']), ('mv2', None))
            self.assertEqual(b1[1][1], {'from': 'idle', 'to': 'working'})
            self.assertTrue(b1[2][1]['resolved'])
            self.assertEqual(b1[2][1]['state'], 'finished')
            self.assertEqual(b1[2][1]['turn'], b1[0][1]['turn'])

            # 2. The forced continuation turn (its injected USER_INPUT is logged before PreInvocation(2, 5), and
            #    invocationNum keeps counting) ends on ERROR.
            append_rows(
                {'step_index': 4, 'source': 'SYSTEM_SDK', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2026-11-24T10:00:04Z', 'content': '<USER_REQUEST>\nfollow-up task\n</USER_REQUEST>'},
            )
            agy_bridge.handle_hook('PreInvocation', {
                'conversationId': conv1, 'invocationNum': 2, 'initialNumSteps': 5,
            }, env=env)
            agy_bridge.handle_hook('Stop', {
                'conversationId': conv1, 'fullyIdle': True, 'terminationReason': 'ERROR',
            }, env=env)
            b2 = drain_all()
            self.assertEqual([k for k, _ in b2], ['turn.started', 'turn.ended'])
            self.assertTrue(b2[0][1]['resolved'])
            self.assertEqual(b2[0][1]['turn'], 'step-4')
            self.assertFalse(b2[0][1]['first_task'])
            self.assertEqual((b2[0][1]['source'], b2[0][1]['message']), ('mv2', fu_id))
            self.assertTrue(b2[1][1]['resolved'])
            self.assertEqual(b2[1][1]['state'], 'error')
            self.assertEqual(b2[1][1]['turn'], b2[0][1]['turn'])

            # 3. Wake-style turn where Antigravity appends a MESSAGE_PRIORITY_LOW restart notice right after
            #    USER_INPUT before PreInvocation (initialNumSteps lands on the notice step), cancelled by Esc
            #    (2 consecutive idle statusLine renders with no Stop hook).
            append_rows(
                {'step_index': 5, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2026-11-24T10:01:00Z', 'content': '<USER_REQUEST>\nwake prompt\n</USER_REQUEST>'},
                {'step_index': 6, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:01:00Z',
                 'content': (
                     '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-24T10:01:00Z sender=system '
                     'priority=MESSAGE_PRIORITY_LOW content=[Notice] All your subagents and background tasks '
                     'have been stopped due to server restart.\n</SYSTEM_MESSAGE>'
                 )},
            )
            agy_bridge.handle_hook('PreInvocation', {
                'conversationId': conv1, 'invocationNum': 0, 'initialNumSteps': 7,
            }, env=env)
            agy_bridge.handle_statusline({'conversation_id': conv1, 'agent_state': 'idle'}, env=env)
            agy_bridge.handle_statusline({'conversation_id': conv1, 'agent_state': 'idle'}, env=env)
            b3 = drain_all()
            self.assertEqual([k for k, _ in b3], ['turn.started', 'agent.status', 'turn.ended'])
            rows_after = core_transcripts.rows(self.root, agent_dir, bodies=False).rows
            self.assertTrue(b3[0][1]['resolved'])
            self.assertEqual(b3[0][1]['source'], 'person')
            self.assertEqual(b3[0][1]['turn'], 'step-5')
            self.assertEqual(b3[0][1]['ref'], rows_after[5].cursor)
            self.assertTrue(b3[2][1]['resolved'])
            self.assertEqual(b3[2][1]['state'], 'interrupted')
            self.assertEqual(b3[2][1]['turn'], 'step-5')
            self.assertEqual(b3[2][1]['ref'], rows_after[6].cursor)
            self.assertNotEqual(b3[0][1]['turn'], b2[0][1]['turn'])

            # 4. Idle wake turn after a cancelled response: mv2 claims KITE and sends the wake ping, statusLine
            #    (working) beats PreInvocation, and PreInvocation injects KITE. Here agy logs the ping (step-8)
            #    before the injected message (step-9); the turn must still resolve to KITE with its message ID.
            append_rows(
                {'step_index': 7, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'CANCELLED',
                 'created_at': '2026-11-24T10:01:05Z', 'content': ''},
            )

            def wake_message(text):
                msg = append_message(agent_dir, text, {'name': 'lead'}, 'follow-up', target_session=conv1)
                update_message(agent_dir, msg['id'], submission_state='accepted', delivery_method='native', attempts=[{
                    'state': 'native_queued', 'mode': 'follow-up', 'message_id': msg['id'],
                    'native_session_id': conv1, 'launch_id': launch_id, 'at': now(),
                }])
                agy_bridge.write_receipt(agent_dir, msg['id'], launch_id=launch_id, native_id=conv1,
                                         route='hook-user-input', submitted_at=now(),
                                         text_sha256=agy_storage.message_hash(text))
                agy_bridge.enqueue_message(agent_dir, launch_id, msg['id'], conv1, text)
                self.assertEqual(agy_bridge.claim_if_idle_head(agent_dir, launch_id, msg['id'], conv1), 'claimed')
                return msg['id']

            def ping_row(step, at):
                return {'step_index': step, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                        'created_at': at,
                        'content': f'<SYSTEM_MESSAGE>\n[Message] timestamp={at} sender=system '
                                   f'priority=MESSAGE_PRIORITY_HIGH content={agy_bridge.WAKE_PING}\n</SYSTEM_MESSAGE>'}

            def injected_row(step, at, text):
                return {'step_index': step, 'source': 'SYSTEM_SDK', 'type': 'USER_INPUT', 'status': 'DONE',
                        'created_at': at, 'content': f'<USER_REQUEST>\n{text}\n</USER_REQUEST>'}

            kite_id = wake_message('KITE')
            agy_bridge.handle_statusline({'conversation_id': conv1, 'agent_state': 'working'}, env=env)
            self.assertEqual(agy_bridge.handle_hook('PreInvocation', {
                'conversationId': conv1, 'invocationNum': 0, 'initialNumSteps': 8,
            }, env=env), user_message('KITE'))
            append_rows(
                ping_row(8, '2026-11-24T10:02:00Z'),
                injected_row(9, '2026-11-24T10:02:00Z', 'KITE'),
                {'step_index': 10, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:02:01Z', 'content': 'KITE'},
            )
            agy_bridge.handle_hook('Stop', {'conversationId': conv1, 'fullyIdle': False}, env=env)
            b4 = drain_all()
            b4_turns = [(k, d) for k, d in b4 if k.startswith('turn.')]
            self.assertEqual([k for k, _ in b4_turns], ['turn.started', 'turn.ended'])
            self.assertTrue(b4_turns[0][1]['resolved'])
            self.assertEqual(b4_turns[0][1]['turn'], 'step-9')
            self.assertEqual((b4_turns[0][1]['source'], b4_turns[0][1]['message']), ('mv2', kite_id))
            self.assertTrue(b4_turns[1][1]['resolved'])
            self.assertEqual(b4_turns[1][1]['turn'], 'step-9')

            # 5. Post-logged task-notification turn right after KITE (step-10 is PLANNER_RESPONSE):
            #    PreInvocation(0, initialNumSteps=11) fires before step-11 is appended; must resolve to step-11,
            #    never walking back across PLANNER_RESPONSE step-10 into the previous turn (F6b regression).
            agy_bridge.handle_hook('PreInvocation', {
                'conversationId': conv1, 'invocationNum': 0, 'initialNumSteps': 11,
            }, env=env)
            append_rows(
                {'step_index': 11, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:02:10Z',
                 'content': f'<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-24T10:02:10Z sender={conv1}/task-1 priority=MESSAGE_PRIORITY_HIGH content=done\n</SYSTEM_MESSAGE>'},
                {'step_index': 12, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:02:11Z', 'tool_calls': [{'name': 'run_command', 'args': {}}]},
            )
            # Cancelled tool call omits step-13; idle statusLine ends turn step-11 as interrupted.
            agy_bridge.handle_statusline({'conversation_id': conv1, 'agent_state': 'idle'}, env=env)
            agy_bridge.handle_statusline({'conversation_id': conv1, 'agent_state': 'idle'}, env=env)
            b5 = drain_all()
            b5_turns = [(k, d) for k, d in b5 if k.startswith('turn.')]
            self.assertEqual([k for k, _ in b5_turns], ['turn.started', 'turn.ended'])
            self.assertTrue(b5_turns[0][1]['resolved'])
            self.assertEqual(b5_turns[0][1]['turn'], 'step-11')
            self.assertEqual(b5_turns[0][1]['source'], 'harness')
            self.assertTrue(b5_turns[1][1]['resolved'])
            self.assertEqual(b5_turns[1][1]['turn'], 'step-11')

            # 6. Idle wake turn G1 after an Esc-cancelled tool call (step-13 omitted): the step-index gap closes the
            #    open tool turn, so G1 injected at step-14 (logged here before its wake ping) is the turn's prompt.
            g1_id = wake_message('G1')
            self.assertEqual(agy_bridge.handle_hook('PreInvocation', {
                'conversationId': conv1, 'invocationNum': 0, 'initialNumSteps': 14,
            }, env=env), user_message('G1'))
            append_rows(
                injected_row(14, '2026-11-24T10:03:00Z', 'G1'),
                ping_row(15, '2026-11-24T10:03:00Z'),
            )
            agy_bridge.handle_statusline({'conversation_id': conv1, 'agent_state': 'idle'}, env=env)
            agy_bridge.handle_statusline({'conversation_id': conv1, 'agent_state': 'idle'}, env=env)
            b6 = drain_all()
            b6_turns = [(k, d) for k, d in b6 if k.startswith('turn.')]
            self.assertEqual([k for k, _ in b6_turns], ['turn.started', 'turn.ended'])
            self.assertEqual(b6_turns[0][1]['turn'], 'step-14')
            self.assertEqual((b6_turns[0][1]['source'], b6_turns[0][1]['message']), ('mv2', g1_id))
            self.assertEqual((b6_turns[1][1]['turn'], b6_turns[1][1]['state']), ('step-14', 'interrupted'))

            # 7. Direct project_turn_event on a PLANNER_RESPONSE step must never walk back into the preceding prompt.
            adapter = AgyAdapter.configured('agy', {})
            sess_obj = SessionHandle(agent_id, 'agy', str(self.work), launch_id=launch_id,
                                     native_id=conv1, home=real_home)
            view_now = adapter.transcript_view(sess_obj)
            from multiverse.harnesses.types import TurnStarted as _TurnStarted
            proj_resp = adapter.project_turn_event(
                sess_obj, view_now, _TurnStarted(turn='step-10', kind='prompt', ref='step-10', source='harness'),
            )
            self.assertIsNone(proj_resp.turn_position)

            # 8. Wake launch carrying resume_message_id attributes turn 1 as source='harness' (never 'person'),
            #    and a duplicate PreInvocation(0, same initialNumSteps) fired ~0.16 s later when Antigravity
            #    attaches its low-priority restart notice must not split the turn or emit a phantom person turn (F6c).
            launch2 = str(uuid4())
            (agent_dir / 'launches' / launch2).mkdir(parents=True)
            wake_msg = append_message(agent_dir, 'wake up', {'name': 'lead'}, 'follow-up', target_session=conv1)
            write(agent_dir / 'runtime.json', {
                'launch_id': launch2, 'state': 'running', 'status': 'idle', 'session_generation': 1,
                'native_bridge': BRIDGE,
            })
            launch_files.write_request(agent_dir, launch2, {
                'argv': ['agy', '--conversation', conv1, '--prompt-interactive=wake up'],
                'expected_native_id': conv1, 'task_launch': False, 'resume_message_id': wake_msg['id'],
            })
            append_rows(
                {'step_index': 16, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2026-11-24T10:04:00Z', 'content': '<USER_REQUEST>\nwake up\n</USER_REQUEST>'},
            )
            env2 = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch2}
            agy_bridge.handle_hook('PreInvocation', {
                'conversationId': conv1, 'invocationNum': 0, 'initialNumSteps': 17,
            }, env=env2)
            # Duplicate PreInvocation(0, initialNumSteps=17) arrives as Antigravity logs the PRIORITY_LOW restart notice.
            append_rows(
                {'step_index': 17, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:04:01Z',
                 'content': (
                     '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-24T10:04:01Z sender=system '
                     'priority=MESSAGE_PRIORITY_LOW content=[Notice] All your subagents and background tasks '
                     'have been stopped due to server restart.\n</SYSTEM_MESSAGE>'
                 )},
            )
            agy_bridge.handle_hook('PreInvocation', {
                'conversationId': conv1, 'invocationNum': 0, 'initialNumSteps': 17,
            }, env=env2)
            append_rows(
                {'step_index': 18, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:04:02Z', 'content': 'AWAKE'},
            )
            agy_bridge.handle_hook('Stop', {'conversationId': conv1, 'fullyIdle': True}, env=env2)
            b8 = drain_all()
            b8_turns = [(k, d) for k, d in b8 if k.startswith('turn.')]
            self.assertEqual([k for k, _ in b8_turns], ['turn.started', 'turn.ended'])
            self.assertTrue(b8_turns[0][1]['resolved'])
            self.assertEqual(b8_turns[0][1]['turn'], 'step-16')
            self.assertEqual(b8_turns[0][1]['source'], 'harness')
            self.assertFalse(b8_turns[0][1]['first_task'])
            self.assertTrue(b8_turns[1][1]['resolved'])
            self.assertEqual(b8_turns[1][1]['turn'], 'step-16')
            self.assertEqual(b8_turns[1][1]['state'], 'finished')

            # 8b. Exact startup-input witness gate (F6a): an unrelated first prompt on a wake launch or spawn
            #     task launch, or a launch whose stored opening USER_INPUT cannot be proved, must stay unattributed
            #     (source='person', attempt=None, first_task=False); a proved wake opener emits attempt=wake_id
            #     with source='harness', first_task=False, and a second turn repeating that text is not attributed.
            launch_unrel = str(uuid4())
            (agent_dir / 'launches' / launch_unrel).mkdir(parents=True)
            unrel_wake = append_message(agent_dir, 'expected wake text', {'name': 'lead'}, 'follow-up', target_session=conv1)
            write(agent_dir / 'runtime.json', {
                'launch_id': launch_unrel, 'state': 'running', 'status': 'idle', 'session_generation': 1,
                'native_bridge': BRIDGE,
            })
            launch_files.write_request(agent_dir, launch_unrel, {
                'argv': ['agy', '--conversation', conv1, '--prompt-interactive=expected wake text'],
                'expected_native_id': conv1, 'task_launch': False, 'resume_message_id': unrel_wake['id'],
                'env': {'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch_unrel},
            })
            append_rows(
                {'step_index': 19, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2026-11-24T10:04:10Z', 'content': '<USER_REQUEST>\nunrelated typed prompt\n</USER_REQUEST>'},
                {'step_index': 20, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:04:11Z', 'content': 'ok'},
            )
            env_unrel = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch_unrel}
            unrel_edges, _ = agy_bridge._on_turn_start(
                agent_dir, launch_unrel, conv1, invocation_num=0, initial_num_steps=20, env=env_unrel,
            )
            self.assertEqual(len(unrel_edges), 1)
            self.assertEqual((unrel_edges[0].source, unrel_edges[0].attempt, unrel_edges[0].first_task),
                             ('person', None, False))
            # Even if turn 2 later repeats the exact wake text, the one-shot startup gate does not attribute it.
            append_rows(
                {'step_index': 21, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2026-11-24T10:04:12Z', 'content': '<USER_REQUEST>\nexpected wake text\n</USER_REQUEST>'},
            )
            agy_bridge.handle_hook('Stop', {'conversationId': conv1, 'fullyIdle': True}, env=env_unrel)
            turn2_edges, _ = agy_bridge._on_turn_start(
                agent_dir, launch_unrel, conv1, invocation_num=0, initial_num_steps=22, env=env_unrel,
            )
            self.assertEqual(len(turn2_edges), 1)
            self.assertEqual((turn2_edges[0].source, turn2_edges[0].attempt, turn2_edges[0].first_task),
                             ('person', None, False))
            # Unrelated first prompt on a spawn --task launch must NOT mark first_task=True.
            conv_unrel_spawn = str(uuid4())
            launch_unrel_spawn = str(uuid4())
            (agent_dir / 'launches' / launch_unrel_spawn).mkdir(parents=True)
            spawn_logs = home / 'brain' / conv_unrel_spawn / '.system_generated' / 'logs'
            spawn_logs.mkdir(parents=True, exist_ok=True)
            (spawn_logs / 'transcript_full.jsonl').write_text(json.dumps({
                'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                'created_at': '2026-11-24T10:04:15Z', 'content': '<USER_REQUEST>\nsomething else\n</USER_REQUEST>',
            }) + '\n')
            launch_files.write_request(agent_dir, launch_unrel_spawn, {
                'argv': ['agy', '--prompt-interactive=expected spawn task'],
                'expected_native_id': None, 'task_launch': True, 'resume_message_id': None,
            })
            unrel_spawn_edges, _ = agy_bridge._on_turn_start(
                agent_dir, launch_unrel_spawn, conv_unrel_spawn, invocation_num=0, initial_num_steps=1,
            )
            self.assertEqual(len(unrel_spawn_edges), 1)
            self.assertEqual((unrel_spawn_edges[0].source, unrel_spawn_edges[0].attempt, unrel_spawn_edges[0].first_task),
                             ('person', None, False))
            # Missing/unreadable transcript or missing initialNumSteps on a wake launch stays unattributed
            # with source='harness', attempt=None, first_task=False (never claiming the person typed it).
            conv_missing = str(uuid4())
            launch_missing = str(uuid4())
            (agent_dir / 'launches' / launch_missing).mkdir(parents=True)
            launch_files.write_request(agent_dir, launch_missing, {
                'argv': ['agy', '--conversation', conv_missing, '--prompt-interactive=expected wake text'],
                'expected_native_id': conv_missing, 'task_launch': False, 'resume_message_id': unrel_wake['id'],
            })
            missing_edges, _ = agy_bridge._on_turn_start(
                agent_dir, launch_missing, conv_missing, invocation_num=0, initial_num_steps=1,
            )
            self.assertEqual(len(missing_edges), 1)
            self.assertEqual((missing_edges[0].source, missing_edges[0].attempt, missing_edges[0].first_task),
                             ('harness', None, False))
            launch_nosteps = str(uuid4())
            (agent_dir / 'launches' / launch_nosteps).mkdir(parents=True)
            launch_files.write_request(agent_dir, launch_nosteps, {
                'argv': ['agy', '--conversation', conv1, '--prompt-interactive=expected wake text'],
                'expected_native_id': conv1, 'task_launch': False, 'resume_message_id': unrel_wake['id'],
            })
            nosteps_edges, _ = agy_bridge._on_turn_start(
                agent_dir, launch_nosteps, conv1, invocation_num=0, initial_num_steps=None,
            )
            self.assertEqual(len(nosteps_edges), 1)
            self.assertEqual((nosteps_edges[0].source, nosteps_edges[0].attempt, nosteps_edges[0].first_task),
                             ('harness', None, False))
            # Real wake opener WITH a trailing PRIORITY_LOW restart notice before PreInvocation proves step-22
            # and emits source='harness', attempt=real_wake['id'], first_task=False.
            launch_real_wake = str(uuid4())
            (agent_dir / 'launches' / launch_real_wake).mkdir(parents=True)
            real_wake = append_message(agent_dir, 'real wake opener', {'name': 'lead'}, 'follow-up', target_session=conv1)
            launch_files.write_request(agent_dir, launch_real_wake, {
                'argv': ['agy', '--conversation', conv1, '--prompt-interactive=real wake opener'],
                'expected_native_id': conv1, 'task_launch': False, 'resume_message_id': real_wake['id'],
                'env': {'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch_real_wake},
            })
            append_rows(
                {'step_index': 22, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2026-11-24T10:04:20Z',
                 'content': '<USER_REQUEST>\nreal wake opener\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\ntime\n</ADDITIONAL_METADATA>'},
                {'step_index': 23, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:04:20Z',
                 'content': '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-24T10:04:20Z sender=system priority=MESSAGE_PRIORITY_LOW content=[Notice] All your subagents and background tasks have been stopped due to server restart.\n</SYSTEM_MESSAGE>'},
            )
            real_wake_edges, _ = agy_bridge._on_turn_start(
                agent_dir, launch_real_wake, conv1, invocation_num=0, initial_num_steps=24,
            )
            self.assertEqual(len(real_wake_edges), 1)
            self.assertEqual((real_wake_edges[0].source, real_wake_edges[0].attempt, real_wake_edges[0].first_task),
                             ('harness', real_wake['id'], False))
            # Close step-22's wake turn and restore runtime.json to launch2 before step 9.
            append_rows(
                {'step_index': 24, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:04:22Z', 'content': 'REAL_AWAKE'},
            )
            write(agent_dir / 'runtime.json', {
                'launch_id': launch2, 'state': 'running', 'status': 'idle', 'session_generation': 1,
                'native_bridge': BRIDGE,
            })

            # 9. Batched SYSTEM_MESSAGE rows delivered together with omitted odd steps between them (e.g. steps
            #    24, 26, 28 before one response at 29) must stay one turn: ['prompt', 'mid_turn', 'mid_turn'].
            append_rows(
                {'step_index': 26, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:05:00Z',
                 'content': '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-24T10:05:00Z sender=system priority=MESSAGE_PRIORITY_HIGH content=batch1\n</SYSTEM_MESSAGE>'},
                {'step_index': 28, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:05:00Z',
                 'content': '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-24T10:05:00Z sender=system priority=MESSAGE_PRIORITY_HIGH content=batch2\n</SYSTEM_MESSAGE>'},
                {'step_index': 30, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:05:00Z',
                 'content': '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-24T10:05:00Z sender=system priority=MESSAGE_PRIORITY_HIGH content=batch3\n</SYSTEM_MESSAGE>'},
                {'step_index': 31, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:05:02Z', 'content': 'BATCH_DONE'},
            )
            batch_view = adapter.transcript_view(sess_obj)
            by_step = {r.ref: r.label for r in batch_view.rows}
            self.assertEqual(
                [by_step['step-26'], by_step['step-28'], by_step['step-30'], by_step['step-31']],
                ['prompt', 'mid_turn', 'mid_turn', 'response'],
            )

            # 10. Messages one PreInvocation reply injects together each get an event at their own row: a woken
            #     follow-up starts the turn and a steer queued meanwhile joins it; two busy steers that waited
            #     through a tool call both join the running turn.
            write(agent_dir / 'runtime.json', {
                'launch_id': launch_id, 'state': 'running', 'status': 'idle', 'session_generation': 1,
                'native_bridge': BRIDGE,
            })

            def steer_message(text):
                msg = append_message(agent_dir, text, {'name': 'lead'}, 'steer', target_session=conv1)
                update_message(agent_dir, msg['id'], submission_state='accepted', delivery_method='native', attempts=[{
                    'state': 'native_queued', 'mode': 'steer', 'message_id': msg['id'],
                    'native_session_id': conv1, 'launch_id': launch_id, 'at': now(),
                }])
                agy_bridge.write_receipt(agent_dir, msg['id'], launch_id=launch_id, native_id=conv1,
                                         route='hook-user-input', submitted_at=now(),
                                         text_sha256=agy_storage.message_hash(text))
                agy_bridge.enqueue_message(agent_dir, launch_id, msg['id'], conv1, text, mode='steer')
                return msg['id']

            def turn_rows(since):
                # Only this section's rows: a new start first closes the earlier section's still-open turn.
                rows = [(kind, data.get('message'),
                         core_transcripts._unpack(data['ref'], core_transcripts.CURSOR_PREFIX)['r'] if data['ref'] else None,
                         data['resolved']) for kind, data in drain_all() if kind.startswith('turn.')]
                return [row for row in rows if row[2] is None or int(row[2].split('-')[1]) >= since]

            def response_row(step, text):
                return {'step_index': step, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                        'created_at': '2026-11-24T10:06:09Z', 'content': text}

            m1_id = wake_message('M1')
            s1_id = steer_message('S1')
            self.assertEqual(agy_bridge.handle_hook('PreInvocation', {
                'conversationId': conv1, 'invocationNum': 0, 'initialNumSteps': 32,
            }, env=env), {'injectSteps': [{'userMessage': 'M1'}, {'userMessage': 'S1'}]})
            append_rows(
                injected_row(32, '2026-11-24T10:06:00Z', 'M1'),
                injected_row(33, '2026-11-24T10:06:00Z', 'S1'),
                ping_row(34, '2026-11-24T10:06:00Z'),
                response_row(35, 'M1 and S1'),
            )
            agy_bridge.handle_hook('Stop', {'conversationId': conv1, 'fullyIdle': True}, env=env)
            self.assertEqual(turn_rows(32), [
                ('turn.started', m1_id, 'step-32', True),
                ('turn.joined', s1_id, 'step-33', True),
                ('turn.ended', None, 'step-35', True),
            ])
            append_rows({'step_index': 36, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                         'created_at': '2026-11-24T10:06:10Z', 'content': '<USER_REQUEST>\ngo on\n</USER_REQUEST>'})
            agy_bridge.handle_hook('PreInvocation', {
                'conversationId': conv1, 'invocationNum': 0, 'initialNumSteps': 37,
            }, env=env)
            append_rows(
                {'step_index': 37, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:06:11Z', 'tool_calls': [{'name': 'run_command', 'args': {}}]},
                {'step_index': 38, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
                 'created_at': '2026-11-24T10:06:12Z', 'content': 'ok'},
            )
            s2_id, s3_id = steer_message('S2'), steer_message('S3')
            self.assertEqual(agy_bridge.handle_hook('PreInvocation', {
                'conversationId': conv1, 'invocationNum': 1, 'initialNumSteps': 39,
            }, env=env), {'injectSteps': [{'userMessage': 'S2'}, {'userMessage': 'S3'}]})
            append_rows(
                injected_row(39, '2026-11-24T10:06:13Z', 'S2'),
                injected_row(40, '2026-11-24T10:06:13Z', 'S3'),
                response_row(41, 'S2 and S3'),
            )
            agy_bridge.handle_hook('Stop', {'conversationId': conv1, 'fullyIdle': True}, env=env)
            self.assertEqual(turn_rows(36), [
                ('turn.started', None, 'step-36', True),
                ('turn.joined', s2_id, 'step-39', True),
                ('turn.joined', s3_id, 'step-40', True),
                ('turn.ended', None, 'step-41', True),
            ])
            # A batch row agy never wrote (a third message at 32) resolves to no row, never the next batch's S2.
            from multiverse.harnesses.types import TurnJoined as _TurnJoined
            lost = adapter.project_turn_event(sess_obj, adapter.transcript_view(sess_obj), _TurnJoined(
                turn='post:32:1', ref='inj:32:1:2', source='harness'))
            self.assertIsNone(lost.row_position)

            # 11. As live on agy 1.5.18: a background task finishes right after a turn's reply, and agy invokes the
            #     model again (invocationNum 1, no Stop) with its notice at step-{initialNumSteps}. The transcript
            #     opens a new turn there, so the reply's turn ends finished and the harness's turn starts. A steer
            #     queued meanwhile waits (which of the two agy would store first is unknown) and goes in at that
            #     turn's end as a turn of its own.
            append_rows({'step_index': 42, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                         'created_at': '2026-11-24T10:06:20Z', 'content': '<USER_REQUEST>\nsay TYPED\n</USER_REQUEST>'})
            agy_bridge.handle_hook('PreInvocation', {
                'conversationId': conv1, 'invocationNum': 0, 'initialNumSteps': 43,
            }, env=env)
            append_rows(response_row(43, 'TYPED'))
            self.assertEqual(agy_bridge.handle_hook('PostInvocation', {
                'conversationId': conv1, 'invocationNum': 0, 'initialNumSteps': 43,
            }, env=env), {})
            s4_id = steer_message('S4')
            self.assertEqual(agy_bridge.handle_hook('PreInvocation', {
                'conversationId': conv1, 'invocationNum': 1, 'initialNumSteps': 44,
            }, env=env), {})
            append_rows(
                {'step_index': 44, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:06:30Z',
                 'content': f'<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-24T10:06:30Z sender={conv1}/task-9 '
                            'priority=MESSAGE_PRIORITY_HIGH content=done\n</SYSTEM_MESSAGE>'},
                response_row(45, 'task done'),
            )
            self.assertEqual(agy_bridge.handle_hook('PostInvocation', {
                'conversationId': conv1, 'invocationNum': 1, 'initialNumSteps': 44,
            }, env=env), inject('S4'))
            append_rows(injected_row(46, '2026-11-24T10:06:31Z', 'S4'))
            agy_bridge.handle_hook('PreInvocation', {
                'conversationId': conv1, 'invocationNum': 2, 'initialNumSteps': 47,
            }, env=env)
            append_rows(response_row(47, 'S4 done'))
            agy_bridge.handle_hook('Stop', {'conversationId': conv1, 'fullyIdle': True}, env=env)
            rows = {row.ref: row.label for row in adapter.transcript_view(sess_obj).rows}
            self.assertEqual((rows['step-44'], rows['step-46']), ('prompt', 'prompt'))
            events = [(kind, data.get('source'), data.get('message'),
                       core_transcripts._unpack(data['ref'], core_transcripts.CURSOR_PREFIX)['r'] if data['ref'] else None,
                       data['resolved']) for kind, data in drain_all() if kind.startswith('turn.')]
            self.assertEqual(events, [
                ('turn.started', 'person', None, 'step-42', True),
                ('turn.ended', None, None, 'step-43', True),
                ('turn.started', 'harness', None, 'step-44', True),
                ('turn.ended', None, None, 'step-45', True),
                ('turn.started', 'mv2', s4_id, 'step-46', True),
                ('turn.ended', None, None, 'step-47', True),
            ])

            # 12. agy invokes the model again after a reply for some other reason, and the transcript keeps one turn:
            #     another hook's force_continue with no input, a server-restart notice (housekeeping, not an input),
            #     or a reply with no text (not a turn end, so a follow-up waits for the real end). None of them
            #     splits the turn. An input the transcript opens a turn at still does, even when Esc stops agy
            #     during that turn's tool call, so neither PostInvocation nor Stop comes.
            def hook(event, **payload):
                return agy_bridge.handle_hook(event, {'conversationId': conv1, **payload}, env=env)

            def typed_row(step, text):
                return {'step_index': step, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                        'created_at': '2026-11-24T10:07:00Z', 'content': f'<USER_REQUEST>\n{text}\n</USER_REQUEST>'}

            def busy_follow_up(text):
                msg = append_message(agent_dir, text, {'name': 'lead'}, 'follow-up', target_session=conv1)
                update_message(agent_dir, msg['id'], submission_state='accepted', delivery_method='native', attempts=[{
                    'state': 'native_queued', 'mode': 'follow-up', 'message_id': msg['id'],
                    'native_session_id': conv1, 'launch_id': launch_id, 'at': now(),
                }])
                agy_bridge.write_receipt(agent_dir, msg['id'], launch_id=launch_id, native_id=conv1,
                                         route='hook-user-input', submitted_at=now(),
                                         text_sha256=agy_storage.message_hash(text))
                agy_bridge.enqueue_message(agent_dir, launch_id, msg['id'], conv1, text)
                return msg['id']

            restart_row = {'step_index': 53, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                           'created_at': '2026-11-24T10:07:05Z',
                           'content': ('<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-24T10:07:05Z sender=system '
                                       'priority=MESSAGE_PRIORITY_LOW content=[Notice] All your subagents and '
                                       'background tasks have been stopped due to server restart.\n</SYSTEM_MESSAGE>')}
            append_rows(typed_row(48, 'say A'))
            hook('PreInvocation', invocationNum=0, initialNumSteps=49)
            append_rows(response_row(49, 'A'))
            self.assertEqual(hook('PostInvocation', invocationNum=0, initialNumSteps=49), {})
            self.assertEqual(hook('PreInvocation', invocationNum=1, initialNumSteps=50), {})
            append_rows(response_row(50, 'A again'))
            hook('PostInvocation', invocationNum=1, initialNumSteps=50)
            hook('Stop', fullyIdle=True)
            append_rows(typed_row(51, 'say B'))
            hook('PreInvocation', invocationNum=0, initialNumSteps=52)
            append_rows(response_row(52, 'B'))
            hook('PostInvocation', invocationNum=0, initialNumSteps=52)
            hook('PreInvocation', invocationNum=1, initialNumSteps=53)
            append_rows(restart_row, response_row(54, 'B again'))
            hook('PostInvocation', invocationNum=1, initialNumSteps=53)
            hook('Stop', fullyIdle=True)
            append_rows(typed_row(55, 'say C'))
            hook('PreInvocation', invocationNum=0, initialNumSteps=56)
            f_id = busy_follow_up('F')
            append_rows({**response_row(56, ''), 'content': ''})
            self.assertEqual(hook('PostInvocation', invocationNum=0, initialNumSteps=56), {})
            self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, f_id), 'queued')
            hook('PreInvocation', invocationNum=1, initialNumSteps=57)
            append_rows(response_row(57, 'C'))
            self.assertEqual(hook('PostInvocation', invocationNum=1, initialNumSteps=57), inject('F'))
            append_rows(injected_row(58, '2026-11-24T10:07:10Z', 'F'))
            hook('PreInvocation', invocationNum=2, initialNumSteps=59)
            append_rows(response_row(59, 'F done'))
            hook('Stop', fullyIdle=True)
            append_rows(typed_row(60, 'say D'))
            hook('PreInvocation', invocationNum=0, initialNumSteps=61)
            append_rows(response_row(61, 'D'))
            hook('PostInvocation', invocationNum=0, initialNumSteps=61)
            self.assertEqual(hook('PreInvocation', invocationNum=1, initialNumSteps=62), {})
            append_rows(
                {'step_index': 62, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:07:20Z',
                 'content': f'<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-24T10:07:20Z sender={conv1}/task-10 '
                            'priority=MESSAGE_PRIORITY_HIGH content=done\n</SYSTEM_MESSAGE>'},
                {'step_index': 63, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2026-11-24T10:07:21Z', 'tool_calls': [{'name': 'run_command', 'args': {}}]},
            )
            agy_bridge.handle_statusline({'conversation_id': conv1, 'agent_state': 'idle'}, env=env)
            agy_bridge.handle_statusline({'conversation_id': conv1, 'agent_state': 'idle'}, env=env)
            rows = {row.ref: row.label for row in adapter.transcript_view(sess_obj).rows}
            self.assertEqual([rows[f'step-{step}'] for step in (50, 53, 56, 62)],
                             ['response', 'injected', 'response', 'prompt'])
            events = [(kind, data.get('source'), data.get('message'), data.get('state'),
                       core_transcripts._unpack(data['ref'], core_transcripts.CURSOR_PREFIX)['r'] if data['ref'] else None,
                       data['resolved']) for kind, data in drain_all() if kind.startswith('turn.')]
            self.assertEqual(events, [
                ('turn.started', 'person', None, None, 'step-48', True),
                ('turn.ended', None, None, 'finished', 'step-50', True),
                ('turn.started', 'person', None, None, 'step-51', True),
                ('turn.ended', None, None, 'finished', 'step-54', True),
                ('turn.started', 'person', None, None, 'step-55', True),
                ('turn.ended', None, None, 'finished', 'step-57', True),
                ('turn.started', 'mv2', f_id, None, 'step-58', True),
                ('turn.ended', None, None, 'finished', 'step-59', True),
                ('turn.started', 'person', None, None, 'step-60', True),
                ('turn.ended', None, None, 'finished', 'step-61', True),
                ('turn.started', 'harness', None, None, 'step-62', True),
                ('turn.ended', None, None, 'interrupted', 'step-63', True),
            ])

    def test_hooks_pin_launch_id_and_post_invocation_yields_to_idle_at_continuation_cap(self):
        """Retained .agents/hooks.json from an earlier resumed launch must never pop the current launch's queue,
        and PostInvocation must yield to Stop and an idle wake after MAX_POST_CONTINUATIONS chained messages, so an
        unproven force_continue limit can never drop a message already marked handed off."""
        agent_id = str(uuid4())
        old_launch = str(uuid4())
        cur_launch = str(uuid4())
        conv_id = str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        (agent_dir / 'launches' / cur_launch).mkdir(parents=True)
        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'agy-stop-cap', 'harness': 'agy',
            'workspace': str(self.work), 'native_session_id': conv_id,
            'native_session_home': os.path.realpath(agy_storage.agy_home()),
        })
        write(agent_dir / 'runtime.json', {
            'launch_id': cur_launch, 'state': 'running', 'status': 'working',
            'session_generation': 1, 'native_bridge': BRIDGE,
        })
        launch_files.write_request(agent_dir, cur_launch, {'expected_native_id': None})
        agy_bridge.write_ls_info(agent_dir, cur_launch, '127.0.0.1:4242', 'csrf-tok', conv_id)
        env = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': cur_launch}
        agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id, 'invocationNum': 0}, env=env)
        total = agy_bridge.MAX_POST_CONTINUATIONS + 2
        msg_ids = []
        for idx in range(total):
            mid = str(uuid4())
            msg_ids.append(mid)
            agy_bridge.write_receipt(agent_dir, mid, launch_id=cur_launch, native_id=conv_id,
                                     route='hook-user-input', submitted_at=now(),
                                     text_sha256=agy_storage.message_hash(f'msg-{idx}'))
            agy_bridge.enqueue_message(agent_dir, cur_launch, mid, conv_id, f'msg-{idx}')
        # 1. A stale prior launch's hook (pinned --launch-id != MV2_LAUNCH_ID) is an instant no-op, from main() too.
        self.assertEqual(post_invocation(agent_dir, conv_id, env, expected_launch_id=old_launch), {})
        self.assertEqual(agy_bridge.followup_status(agent_dir, cur_launch, msg_ids[0]), ('queued', None))
        self.assertEqual(agy_bridge.handle_hook('PostInvocation', {'conversationId': conv_id}, env=env), inject('msg-0'))
        import io
        with patch.dict(os.environ, env, clear=False), \
                patch('sys.stdin', io.StringIO(json.dumps({'conversationId': conv_id}))), \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(agy_bridge.main(['hook', 'PostInvocation', '--launch-id', old_launch]), 0)
            self.assertEqual(json.loads(out.getvalue()), {})
        self.assertEqual(agy_bridge.followup_status(agent_dir, cur_launch, msg_ids[1]), ('queued', None))
        # 2. Chained continuations (each followed by agy's next PreInvocation) inject in FIFO order up to the cap.
        for idx in range(1, agy_bridge.MAX_POST_CONTINUATIONS):
            agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id, 'invocationNum': idx}, env=env)
            self.assertEqual(post_invocation(agent_dir, conv_id, env), inject(f'msg-{idx}'))
            self.assertEqual(agy_bridge.followup_status(agent_dir, cur_launch, msg_ids[idx]), ('handed_off', None))
        # 3. The next turn-ending step yields without popping; Stop closes the turn and kicks the idle wake.
        yield_idx = agy_bridge.MAX_POST_CONTINUATIONS
        agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id, 'invocationNum': yield_idx}, env=env)
        self.assertEqual(post_invocation(agent_dir, conv_id, env), {})
        self.assertEqual(agy_bridge.followup_status(agent_dir, cur_launch, msg_ids[yield_idx]), ('queued', None))
        with patch.object(agy_bridge, '_spawn_idle_flush', return_value=True) as spawn_mock:
            self.assertEqual(agy_bridge.handle_hook('Stop', {'conversationId': conv_id, 'fullyIdle': True}, env=env), {})
        spawn_mock.assert_called_once()
        self.assertEqual(read(agent_dir / 'launches' / cur_launch / agy_bridge.FOLLOWUPS_FILE)['post_continue_streak'], 0)
        # 4. A fresh turn chains PostInvocation continuations again.
        agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id, 'invocationNum': 0}, env=env)
        self.assertEqual(post_invocation(agent_dir, conv_id, env), inject(f'msg-{yield_idx}'))

    def test_agy_mouse_mode_on_task_and_wake_keeps_bridge_readiness(self):
        """Bridged agy --task and wake launches enable session-scoped tmux mouse via CommandSpec.mouse while keeping
        attachment=None so readiness stays held until AgyAdapter.attachment_ready() sees bridge registration; plain
        and promptless launches also request mouse and runner_listen."""
        self._trust_workspace()
        fake_agy = self.work / 'agy-mouse-stub'
        fake_agy.write_text('#!/bin/sh\necho "agy 1.5.17"\n')
        fake_agy.chmod(0o755)
        adapter = AgyAdapter.configured('agy', {'executable': str(fake_agy)})
        plain_adapter = AgyAdapter.configured('agy', {'executable': str(fake_agy), 'inbox_bridge': False})
        values = self._values(task='')
        plain_cmd = plain_adapter.spawn(LaunchContext('spawn', values, 'gemini-4-neon-medium'))
        self.assertTrue(plain_cmd.mouse)
        self.assertTrue(plain_cmd.runner_listen)
        promptless = adapter.spawn(LaunchContext('spawn', values, 'gemini-4-neon-medium'))
        self.assertTrue(promptless.mouse)
        self.assertTrue(promptless.runner_listen)
        self.assertEqual(promptless.attachment.readiness, 'process')

        backend = Mock()
        terminal = {'socket': str(self.work / 'fake-tmux.sock'), 'session': '$7', 'pane': '%7'}
        backend.create.return_value = backend.respawn.return_value = terminal
        with patch.object(lifecycle.harnesses, 'load', return_value=adapter), \
             patch.object(lifecycle, 'Tmux', return_value=backend), \
             patch.object(lifecycle, 'observe', return_value={'live': 'alive'}):
            # 1. Bridged --task spawn: mouse enabled on tmux session, readiness held before bridge handoff, released after.
            started = lifecycle.start(self.root, name='agy-task', task='run task', harness='agy')
            backend.run.assert_any_call('set-option', '-t', '$7', 'mouse', 'on')
            agent_dir = self.root / 'state' / 'agents' / started['id']
            launch_id = started['runtime']['launch_id']
            req = read(agent_dir / 'launches' / launch_id / 'request.json')
            self.assertTrue(req['mouse'])
            self.assertTrue(req['runner_listen'])
            self.assertIsNone(req['attachment'])
            write(agent_dir / 'runtime.json', {
                **read(agent_dir / 'runtime.json'),
                'state': 'running', 'pid': 1001, 'startup_checked': True, 'startup_delivery': 'ready',
            })
            self.assertFalse(lifecycle.wait_ready(self.root, agent_dir, launch_id, adapter, .01)['ready'])
            conv_id = str(uuid4())
            self._create_saved_conversation(conv_id)
            write(agent_dir / 'properties.json', {**read(agent_dir / 'properties.json'), 'native_session_id': conv_id})
            write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'native_bridge': BRIDGE})
            self.assertTrue(lifecycle.wait_ready(self.root, agent_dir, launch_id, adapter, .01)['ready'])

            # 2. Bridged wake (resume with resume_prompt): mouse enabled, readiness held before bridge handoff, released after.
            backend.run.reset_mock()
            write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'state': 'dormant', 'native_bridge': None})
            with patch.object(lifecycle, 'observe', return_value={'live': 'dormant'}):
                woke = lifecycle.start(
                    self.root, resume=started['id'], harness='agy', resume_prompt='wake up',
                )
            backend.run.assert_any_call('set-option', '-t', '$7', 'mouse', 'on')
            wake_launch = woke['runtime']['launch_id']
            wake_req = read(agent_dir / 'launches' / wake_launch / 'request.json')
            self.assertTrue(wake_req['mouse'])
            self.assertTrue(wake_req['runner_listen'])
            self.assertIsNone(wake_req['attachment'])
            write(agent_dir / 'runtime.json', {
                **read(agent_dir / 'runtime.json'),
                'state': 'running', 'pid': 1002, 'startup_checked': True, 'startup_delivery': 'ready',
                'native_bridge': None,
            })
            self.assertFalse(lifecycle.wait_ready(self.root, agent_dir, wake_launch, adapter, .01)['ready'])
            write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'native_bridge': BRIDGE})
            self.assertTrue(lifecycle.wait_ready(self.root, agent_dir, wake_launch, adapter, .01)['ready'])

    def test_f2_f9_pre_ls_queue_f3_workspace_trust_and_f5_runner_listen(self):
        """SessionStart/PreInvocation must unlock bridge readiness without agy-ls.json, pre-agentapi busy and idle
        sends must queue visibly without failing or double-delivering, and workspace_trust must require an exact
        resolved match in readable settings.json before any task/wake launch."""
        from multiverse.tools import deliver as deliver_tool, spawn as spawn_tool
        from multiverse.universe.mailbox import append_message, update_message

        fake_agy = self.work / 'agy-f235-stub'
        flush_log = self.work / 'f2-flush.jsonl'
        fake_agy.write_text(
            f'#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n'
            'if sys.argv[1:] == ["--version"]:\n    print("agy 1.5.17"); sys.exit(0)\n'
            'if sys.argv[1:3] == ["agentapi", "send-message"]:\n'
            f'    with Path({str(flush_log)!r}).open("a") as f: f.write(json.dumps({{"id": sys.argv[3], "text": sys.argv[4]}}) + "\\n")\n'
            '    print(json.dumps({"response": {"sendMessage": {"recipientId": sys.argv[3]}}})); sys.exit(0)\n'
        )
        fake_agy.chmod(0o755)
        adapter = AgyAdapter.configured('agy', {'executable': str(fake_agy)})

        # F3: read-only workspace_trust matrix (exact resolved match only; never writes to Antigravity home).
        env_home = {'HOME': str(self.work)}
        ws_real = (self.work / 'trusted-ws').resolve()
        ws_real.mkdir()
        ws_sub = ws_real / 'subdir'
        ws_sub.mkdir()
        ws_link = self.work / 'link-ws'
        ws_link.symlink_to(ws_real)
        settings_path = self.work / '.gemini' / 'antigravity-cli' / 'settings.json'
        self.assertEqual(adapter.workspace_trust(str(ws_real), environment=env_home), 'unknown')
        self.assertFalse(settings_path.exists())
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps({'trustedWorkspaces': [str(ws_real)]}) + '\n')
        self.assertEqual(adapter.workspace_trust(str(ws_real), environment=env_home), 'trusted')
        self.assertEqual(adapter.workspace_trust(str(ws_sub), environment=env_home), 'untrusted')
        self.assertEqual(adapter.workspace_trust(str(ws_link), environment=env_home), 'trusted')
        # Unreadable, corrupt, missing-HOME, or relative inputs fail closed to 'unknown'.
        settings_path.chmod(0o000)
        try:
            self.assertEqual(adapter.workspace_trust(str(ws_real), environment=env_home), 'unknown')
        finally:
            settings_path.chmod(0o600)
        self.assertEqual(adapter.workspace_trust('relative/path', environment=env_home), 'unknown')
        self.assertEqual(adapter.workspace_trust(str(ws_real), environment={}), 'unknown')
        self.assertEqual(adapter.workspace_trust(str(ws_real), environment={'HOME': str(self.work / 'no-such-home')}), 'unknown')
        settings_path.write_text('{not json')
        self.assertEqual(adapter.workspace_trust(str(ws_real), environment=env_home), 'unknown')
        settings_path.write_text(json.dumps({'trustedWorkspaces': [123]}))
        self.assertEqual(adapter.workspace_trust(str(ws_real), environment=env_home), 'unknown')
        settings_path.write_text(json.dumps({'colorScheme': 'dark'}))
        self.assertEqual(adapter.workspace_trust(str(ws_real), environment=env_home), 'untrusted')

        # End-to-end F3 refusal through lifecycle/spawn: untrusted workspace refuses --task and preserves input,
        # allows promptless spawn, then accepts --task once trusted.
        backend = Mock()
        backend.create.return_value = {'socket': str(self.work / 'fake-tmux.sock'), 'session': '$9', 'pane': '%9'}
        with patch.object(lifecycle.harnesses, 'load', return_value=adapter), \
                patch.object(lifecycle, 'Tmux', return_value=backend):
            refused = spawn_tool.cli_run(self.root, name='untrusted-task', harness='agy', task='secret task', json=True)
            self.assertFalse(refused['ok'])
            self.assertIn('without a task and approve workspace trust', refused['error'])
            backend.create.assert_not_called()
            saved_tasks = sorted((self.root / 'state').glob('startup-task-*.md'))
            self.assertEqual(len(saved_tasks), 1)
            self.assertEqual(saved_tasks[0].read_text(), 'secret task')
            promptless_ok = spawn_tool.run(self.root, name='untrusted-idle', harness='agy')
            self.assertEqual(promptless_ok['name'], 'untrusted-idle')
            self._trust_workspace()
            trusted_ok = spawn_tool.run(self.root, name='untrusted-task', harness='agy', task_file=saved_tasks[0])
            self.assertEqual(trusted_ok['name'], 'untrusted-task')
            t_launch = self.root / 'state' / 'agents' / trusted_ok['id'] / 'launches' / trusted_ok['runtime']['launch_id']
            self.assertTrue(read(t_launch / 'request.json')['task_trust'])
            self.assertTrue(read(t_launch / 'request.json')['runner_listen'])

        # AG-2: unsupported permissions.deny (personal or harness --settings) and unsupported harness permissions.ask
        # refuse spawn/resume/wake before tmux with LaunchRefused, preserving spawn --task as startup-task-*.md and
        # keeping wake messages retryable in the mailbox; ignored personal permissions.ask rules drop with a notice.
        from multiverse.tools import send as send_tool
        from multiverse.universe import agents as agents_mod, mailbox as mailbox_mod
        ag2_home = self.work / 'ag2-home'
        ag2_personal = ag2_home / '.gemini' / 'antigravity-cli' / 'settings.json'
        ag2_personal.parent.mkdir(parents=True, exist_ok=True)
        ag2_personal.write_text(json.dumps({
            'trustedWorkspaces': [str(self.work.resolve())],
            'permissions': {
                'ask': [
                    'write_file(~/notes)',
                    'read_file(docs/b.txt)',
                    'write_file(~/docs/*)',
                    'read_file(~otheruser/docs)',
                    'read_file($HOME/docs)',
                    'read_file(',
                ],
            },
        }))
        ag2_values = self._values(workspace=str(self.work), task='ag2 task')
        ag2_env = {'HOME': str(ag2_home), 'MV2_UNIVERSE': str(self.root)}
        p_ask_cmd = AgyAdapter.configured('agy', {}).spawn(
            LaunchContext('spawn', ag2_values, 'gemini-3.8-flash-low', environment=ag2_env),
        )
        p_ask_perms = json.loads(p_ask_cmd.launch_files['settings.json'])['permissions']
        self.assertEqual(p_ask_perms['ask'], [f'write_file({ag2_home.resolve() / "notes"})', 'read_file(docs/b.txt)'])
        ask_notices = [n for n in p_ask_cmd.notices if 'Left out unsupported personal permissions.ask' in n]
        self.assertEqual(len(ask_notices), 1)
        self.assertIn(str(ag2_personal), ask_notices[0])
        self.assertNotIn('1.5.16', ask_notices[0])
        for ignored_rule in ('write_file(~/docs/*)', 'read_file(~otheruser/docs)', 'read_file($HOME/docs)', 'read_file('):
            self.assertIn(ignored_rule, ask_notices[0])

        # Harness --settings file with unsupported deny and ask rules refuses up front naming every rule and file
        # (pinned to 1.5.21 where relative deny rules break the sandbox; 1.5.22+ relative deny behavior tested below).
        bad_rules_file = self.work / 'bad-agy-rules.json'
        bad_rules_file.write_text(json.dumps({
            'permissions': {
                'deny': [
                    'read_file(~/private/**)',
                    'write_file(build/**)',
                    'write_file(.env)',
                    'read_file(~otheruser/.ssh)',
                    'read_file($HOME/secret)',
                    'read_file(',
                ],
                'ask': ['write_file(~/docs/*)', 'read_file(~otheruser/docs)'],
            },
        }))
        bad_file_adapter = AgyAdapter.configured('agy', {'args': ['--settings', str(bad_rules_file)]})
        with patch.object(agy, 'agy_version', return_value=(1, 5, 21)):
            with self.assertRaises(LaunchRefused) as err_file:
                bad_file_adapter.spawn(LaunchContext('spawn', ag2_values, 'gemini-3.8-flash-low', environment=ag2_env))
            msg_file = str(err_file.exception)
            self.assertIn('absolute path with no glob', msg_file)
            self.assertIn(str(bad_rules_file), msg_file)
            for bad_rule in (
                'read_file(~/private/**)', 'write_file(build/**)', 'write_file(.env)',
                'read_file(~otheruser/.ssh)', 'read_file($HOME/secret)', 'read_file(',
                'write_file(~/docs/*)', 'read_file(~otheruser/docs)',
            ):
                self.assertIn(bad_rule, msg_file)

            # Inline harness.json --settings unsupported deny names harness.json --settings.
            inline_bad_adapter = AgyAdapter.configured('agy', {'args': [
                '--settings', '{{"permissions": {{"deny": ["write_file(.env)"]}}}}',
            ]})
            with self.assertRaises(LaunchRefused) as err_inline:
                inline_bad_adapter.spawn(LaunchContext('spawn', ag2_values, 'gemini-3.8-flash-low', environment=ag2_env))
            self.assertIn('write_file(.env)', str(err_inline.exception))
            self.assertIn('harness.json --settings', str(err_inline.exception))

            # Personal settings.json unsupported deny refuses (even in auto mode) naming personal settings.json.
            ag2_personal.write_text(json.dumps({
                'trustedWorkspaces': [str(self.work.resolve())],
                'permissions': {'deny': ['read_file(~/private/**)', 'write_file(.env)']},
            }))
            personal_deny_adapter = AgyAdapter.configured('agy', {})
            with self.assertRaises(LaunchRefused) as err_personal:
                personal_deny_adapter.spawn(LaunchContext('spawn', ag2_values, 'gemini-3.8-flash-low', environment=ag2_env))
            self.assertIn('read_file(~/private/**)', str(err_personal.exception))
            self.assertIn('write_file(.env)', str(err_personal.exception))
            self.assertIn(str(ag2_personal), str(err_personal.exception))

            # Resume also refuses up front with LaunchRefused.
            ag2_conv = str(uuid4())
            ag2_conv_dir = ag2_home / '.gemini' / 'antigravity-cli' / 'conversations'
            ag2_conv_dir.mkdir(parents=True, exist_ok=True)
            (ag2_conv_dir / f'{ag2_conv}.db').write_bytes(b'SQLite format 3\x00')
            ag2_agy_home = os.path.realpath(ag2_home / '.gemini' / 'antigravity-cli')
            ag2_session = SessionHandle(ag2_values['agent_id'], 'agy', str(self.work),
                                        native_id=ag2_conv, home=ag2_agy_home)
            with self.assertRaises(LaunchRefused) as err_resume:
                bad_file_adapter.resume(ag2_session, LaunchContext('resume', ag2_values, environment=ag2_env))
            self.assertIn('read_file(~/private/**)', str(err_resume.exception))
            self.assertIn(str(bad_rules_file), str(err_resume.exception))

            # Plain / launch-only path (inbox_bridge: False and too-old-bridge auto fallback) runs the same deny/ask
            # refusal check before returning (including unexpanded ~/ deny rules, since launch-only writes no launch file).
            plain_bad_file = AgyAdapter.configured('agy', {'inbox_bridge': False, 'args': ['--settings', str(bad_rules_file)]})
            with self.assertRaises(LaunchRefused) as err_plain_file:
                plain_bad_file.spawn(LaunchContext('spawn', ag2_values, 'gemini-3.8-flash-low', environment=ag2_env))
            self.assertIn('read_file(~/private/**)', str(err_plain_file.exception))
            self.assertIn(str(bad_rules_file), str(err_plain_file.exception))
            plain_personal_only = AgyAdapter.configured('agy', {'inbox_bridge': False})
            with self.assertRaises(LaunchRefused) as err_plain_personal:
                plain_personal_only.spawn(LaunchContext('spawn', ag2_values, 'gemini-3.8-flash-low', environment=ag2_env))
            self.assertIn('write_file(.env)', str(err_plain_personal.exception))
            self.assertIn(str(ag2_personal), str(err_plain_personal.exception))
            # Plain / launch-only path with no explicit settings refuses unexpanded ~/ in personal settings (since agy reads
            # personal settings directly); explicit --settings with permissions layers and expands ~/ into launch settings.json.
            tilde_personal_home = self.work / 'ag2-tilde-personal-home'
            tilde_personal = tilde_personal_home / '.gemini' / 'antigravity-cli' / 'settings.json'
            tilde_personal.parent.mkdir(parents=True, exist_ok=True)
            tilde_personal.write_text(json.dumps({'permissions': {'deny': ['read_file(~/private)']}}))
            with self.assertRaises(LaunchRefused) as err_plain_tilde:
                plain_personal_only.spawn(LaunchContext(
                    'spawn', ag2_values, 'gemini-3.8-flash-low',
                    environment={'HOME': str(tilde_personal_home), 'MV2_UNIVERSE': str(self.root)},
                ))
            self.assertIn('read_file(~/private)', str(err_plain_tilde.exception))
            self.assertIn('launch-only', str(err_plain_tilde.exception))
            tilde_only_file = self.work / 'tilde-deny-rules.json'
            tilde_only_file.write_text(json.dumps({'permissions': {'deny': ['read_file(~/private)']}}))
            plain_tilde = AgyAdapter.configured('agy', {'inbox_bridge': False, 'args': ['--settings', str(tilde_only_file)]})
            ag2_clean_home = self.work / 'ag2-clean-home'
            ag2_clean_home.mkdir(parents=True, exist_ok=True)
            plain_tilde_cmd = plain_tilde.spawn(LaunchContext(
                'spawn', ag2_values, 'gemini-3.8-flash-low',
                environment={'HOME': str(ag2_clean_home), 'MV2_UNIVERSE': str(self.root)},
            ))
            self.assertIn('settings.json', plain_tilde_cmd.launch_files)
            self.assertEqual(
                json.loads(plain_tilde_cmd.launch_files['settings.json'])['permissions']['deny'],
                [f'read_file({ag2_clean_home.resolve() / "private"})'],
            )
            self.assertIn(str(Path(ag2_values['launch_dir']) / 'settings.json'), plain_tilde_cmd.argv)
            with patch.object(agy, 'bridge_problem', return_value='Antigravity CLI is too old'):
                with self.assertRaises(LaunchRefused) as err_old_bridge:
                    bad_file_adapter.spawn(LaunchContext('spawn', ag2_values, 'gemini-3.8-flash-low', environment=ag2_env))
            self.assertIn('read_file(~/private/**)', str(err_old_bridge.exception))

        # On Antigravity 1.5.22+, clean workspace-relative deny rules (e.g. .env) are enforced by both file tools and
        # sandboxed shell commands and are accepted with the OS sandbox on, while globs, .. traversal, symlinks and
        # unexpandable paths are still refused (and unknown / < 1.5.22 versions still refuse relative deny rules).
        rel_only_adapter = AgyAdapter.configured('agy', {'args': [
            '--settings', '{{"permissions": {{"deny": ["read_file(.env)", "write_file(.env)"]}}}}',
        ]})
        rel_clean_env = {'HOME': str(ag2_clean_home), 'MV2_UNIVERSE': str(self.root)}
        with patch.object(agy, 'agy_version', return_value=(1, 5, 22)):
            rel_cmd = rel_only_adapter.spawn(LaunchContext('spawn', ag2_values, 'gemini-3.8-flash-low', environment=rel_clean_env))
            self.assertEqual(
                json.loads(rel_cmd.launch_files['settings.json'])['permissions']['deny'],
                ['read_file(.env)', 'write_file(.env)'],
            )
            rel_plain = AgyAdapter.configured('agy', {'inbox_bridge': False, 'args': [
                '--settings', '{{"permissions": {{"deny": ["write_file(.env)"]}}}}',
            ]}).spawn(LaunchContext('spawn', ag2_values, 'gemini-3.8-flash-low', environment=rel_clean_env))
            self.assertEqual(rel_plain.native_mode['mode'], 'plain')
            # Globs, .. traversal and workspace symlinks still refuse on 1.5.22+.
            sym_target = self.work / 'real-secret.txt'
            sym_target.write_text('secret\n')
            sym_link = self.work / 'link.env'
            sym_link.symlink_to(sym_target)
            for still_bad in ('read_file(secret/**)', 'write_file(../outside)', 'read_file(link.env)'):
                with self.subTest(v1522_refused=still_bad):
                    bad_1522 = AgyAdapter.configured('agy', {'args': [
                        '--settings', f'{{{{"permissions": {{{{"deny": ["{still_bad}"]}}}}}}}}',
                    ]})
                    with self.assertRaises(LaunchRefused) as err_1522:
                        bad_1522.spawn(LaunchContext('spawn', ag2_values, 'gemini-3.8-flash-low', environment=rel_clean_env))
                    self.assertIn(still_bad, str(err_1522.exception))
        with patch.object(agy, 'agy_version', return_value=None):
            with self.assertRaises(LaunchRefused):
                rel_only_adapter.spawn(LaunchContext('spawn', ag2_values, 'gemini-3.8-flash-low', environment=rel_clean_env))

        # Sandbox-off CLI flags (--dangerously-skip-permissions / --sandbox=false) disable exebox while CoversPath
        # still enforces absolute and workspace-relative non-glob deny rules: personal relative deny works, personal
        # glob deny is left out with a notice, harness relative deny works, and harness glob deny still refuses.
        # Conversely, settings.json sandbox: {enabled: false} without CLI flags does NOT disable exebox.
        ag2_dsp_home = self.work / 'ag2-dsp-home'
        ag2_dsp_personal = ag2_dsp_home / '.gemini' / 'antigravity-cli' / 'settings.json'
        ag2_dsp_personal.parent.mkdir(parents=True, exist_ok=True)
        ag2_dsp_personal.write_text(json.dumps({
            'permissions': {'deny': ['write_file(.env)', 'read_file(~/private)', 'read_file(~/private/**)']},
        }))
        ag2_dsp_env = {'HOME': str(ag2_dsp_home), 'MV2_UNIVERSE': str(self.root)}
        for off_flag in ('--dangerously-skip-permissions', '--sandbox=false'):
            dsp_adapter = AgyAdapter.configured('agy', {'args': [off_flag]})
            dsp_cmd = dsp_adapter.spawn(LaunchContext('spawn', ag2_values, 'gemini-3.8-flash-low', environment=ag2_dsp_env))
            dsp_perms = json.loads(dsp_cmd.launch_files['settings.json'])['permissions']
            self.assertEqual(
                dsp_perms['deny'],
                ['write_file(.env)', f'read_file({ag2_dsp_home.resolve() / "private"})'],
            )
            deny_notices = [n for n in dsp_cmd.notices if 'Left out unsupported personal permissions.deny' in n]
            self.assertEqual(len(deny_notices), 1)
            self.assertIn('read_file(~/private/**)', deny_notices[0])
            self.assertIn(str(ag2_dsp_personal), deny_notices[0])
        dsp_rel_harness = AgyAdapter.configured('agy', {'args': [
            '--dangerously-skip-permissions', '--settings', '{{"permissions": {{"deny": ["write_file(.env)"]}}}}',
        ]})
        dsp_rel_cmd = dsp_rel_harness.spawn(LaunchContext(
            'spawn', ag2_values, 'gemini-3.8-flash-low',
            environment={'HOME': str(ag2_clean_home), 'MV2_UNIVERSE': str(self.root)},
        ))
        self.assertEqual(json.loads(dsp_rel_cmd.launch_files['settings.json'])['permissions']['deny'], ['write_file(.env)'])
        dsp_glob_harness = AgyAdapter.configured('agy', {'args': [
            '--dangerously-skip-permissions', '--settings', str(bad_rules_file),
        ]})
        with self.assertRaises(LaunchRefused) as err_dsp_glob:
            dsp_glob_harness.spawn(LaunchContext(
                'spawn', ag2_values, 'gemini-3.8-flash-low',
                environment={'HOME': str(ag2_clean_home), 'MV2_UNIVERSE': str(self.root)},
            ))
        self.assertIn('read_file(~/private/**)', str(err_dsp_glob.exception))
        self.assertNotIn('write_file(.env)', str(err_dsp_glob.exception))
        settings_sandbox_false = AgyAdapter.configured('agy', {'args': [
            '--settings', '{{"sandbox": {{"enabled": false}}, "permissions": {{"deny": ["write_file(.env)"]}}}}',
        ]})
        with patch.object(agy, 'agy_version', return_value=(1, 5, 21)):
            with self.assertRaises(LaunchRefused):
                settings_sandbox_false.spawn(LaunchContext(
                    'spawn', ag2_values, 'gemini-3.8-flash-low',
                    environment={'HOME': str(ag2_clean_home), 'MV2_UNIVERSE': str(self.root)},
                ))

        # End-to-end lifecycle refusal: task-bearing spawn saves startup-task-*.md without reserving the name or
        # touching tmux; promptless spawn refuses without saving a task file; wake stays retryable in the mailbox.
        for old_task in (self.root / 'state').glob('startup-task-*.md'):
            old_task.unlink()
        ag2_backend = Mock()
        ag2_backend.create.return_value = {'socket': str(self.work / 'ag2-tmux.sock'), 'session': '$8', 'pane': '%8'}
        with patch.dict(os.environ, {'HOME': str(ag2_home)}, clear=False), \
                patch.object(lifecycle.harnesses, 'load', return_value=personal_deny_adapter), \
                patch.object(lifecycle, 'Tmux', return_value=ag2_backend):
            refused_spawn = spawn_tool.cli_run(
                self.root, name='ag2-denied-spawn', harness='agy', task='keep this task', json=True,
            )
            self.assertFalse(refused_spawn['ok'])
            self.assertIn('read_file(~/private/**)', refused_spawn['error'])
            self.assertIn(str(ag2_personal), refused_spawn['error'])
            self.assertIn('Saved input:', refused_spawn['error'])
            ag2_backend.create.assert_not_called()
            self.assertNotIn('ag2-denied-spawn', [read(p)['name'] for p in agents_mod.record_paths(self.root)])
            ag2_saved = sorted((self.root / 'state').glob('startup-task-*.md'))
            self.assertEqual(len(ag2_saved), 1)
            self.assertEqual(ag2_saved[0].read_text(), 'keep this task')
            self.assertEqual(stat.S_IMODE(ag2_saved[0].stat().st_mode), 0o600)
            ag2_saved[0].unlink()

            refused_promptless = spawn_tool.cli_run(self.root, name='ag2-denied-idle', harness='agy', json=True)
            self.assertFalse(refused_promptless['ok'])
            self.assertIn('read_file(~/private/**)', refused_promptless['error'])
            ag2_backend.create.assert_not_called()
            self.assertFalse(list((self.root / 'state').glob('startup-task-*.md')))

            wake_id, wake_launch = str(uuid4()), str(uuid4())
            wake_dir = self.root / 'state' / 'agents' / wake_id
            (wake_dir / 'launches' / wake_launch).mkdir(parents=True)
            write(wake_dir / 'properties.json', {
                'id': wake_id, 'name': 'ag2-wake', 'harness': 'agy', 'workspace': str(self.work),
                'task': 'original task',
                'universe_id': read(self.root / 'universe.json')['id'],
                'native_session_id': ag2_conv, 'native_session_home': ag2_agy_home,
            })
            write(wake_dir / 'runtime.json', {'launch_id': wake_launch, 'state': 'dormant'})
            wake_errors = []
            with patch.object(lifecycle, 'observe', return_value={'live': 'dormant'}), \
                    patch.object(native, 'observe', return_value={'live': 'dormant'}):
                wake_res = send_tool.run(
                    self.root, agent='ag2-wake', text='retryable wake', delivery='follow-up',
                    _present_error=wake_errors.append,
                )
            self.assertFalse(wake_res['ok'])
            self.assertEqual(len(wake_errors), 1)
            self.assertIn('read_file(~/private/**)', wake_errors[0])
            self.assertIn(str(ag2_personal), wake_errors[0])
            self.assertEqual(wake_errors[0].count('mv2 deliver ag2-wake --retry'), 1)
            ag2_backend.create.assert_not_called()
            [wake_msg] = mailbox_mod.inbox(wake_dir, all_messages=True)['messages']
            self.assertEqual(wake_msg['tracking']['submission_state'], 'failed')
            self.assertFalse(list((self.root / 'state').glob('startup-task-*.md')))

        # F2 & F9: SessionStart binds conversation and activates bridge readiness without agy-ls.json.
        agent_id, launch_id, conv_id = str(uuid4()), str(uuid4()), str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        launch_dir = agent_dir / 'launches' / launch_id
        launch_dir.mkdir(parents=True)
        home = self._create_saved_conversation(conv_id)
        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'prels', 'harness': 'agy', 'workspace': str(self.work),
            'universe_id': read(self.root / 'universe.json')['id'],
            'native_session_provider': 'agy', 'native_session_id': None,
            'native_session_home': os.path.realpath(home),
        })
        write(agent_dir / 'runtime.json', {
            'launch_id': launch_id, 'state': 'running', 'status': 'unknown', 'pid': 4242,
            'startup_checked': True, 'startup_delivery': 'ready',
            'control_endpoint': {'transport': 'unix-json', 'address': str(self.work / 'rpc.sock')},
            'native_mode': {'policy': 'auto', 'mode': 'bridge', 'fallback_reason': None, 'bridge': BRIDGE},
            'native_bridge': None,
        })
        write(self.root / 'harnesses' / 'agy' / 'harness.json', {
            'schema': 2, 'adapter': 'agy', 'settings': {'executable': str(fake_agy)},
        })
        launch_files.write_request(agent_dir, launch_id, {
            'expected_native_id': None, 'argv': [str(fake_agy), '--prompt-interactive=first'],
            'env': {}, 'unset_env': [], 'cleanup_files': [agy_bridge.LS_FILE], 'shell_callback': True,
        })
        env = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch_id}
        with patch.object(lifecycle, 'observe', return_value={'live': 'alive'}):
            self.assertFalse(lifecycle.wait_ready(self.root, agent_dir, launch_id, adapter, .01)['ready'])
            agy_bridge.handle_hook('SessionStart', {'conversationId': conv_id}, env=env)
            self.assertEqual(read(agent_dir / 'runtime.json')['native_bridge'], BRIDGE)
            self.assertTrue(lifecycle.wait_ready(self.root, agent_dir, launch_id, adapter, .01)['ready'])

        # Missing agy-ls.json before the first mv2 command is NOT a connection problem; corrupt agy-ls.json IS.
        sess = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        self.assertIsNone(adapter.connection_problem(sess))
        bad_ls = agy_bridge.ls_path(agent_dir, launch_id)
        bad_ls.write_text('{corrupt')
        bad_ls.chmod(0o600)
        self.assertIsNotNone(adapter.connection_problem(sess))
        bad_ls.unlink()

        # Busy follow-up BEFORE agy-ls.json queues for the hooks and the turn-ending PostInvocation injects it once.
        agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id, 'invocationNum': 0, 'initialNumSteps': 1}, env=env)
        busy_sess = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        m_busy = str(uuid4())
        busy_exec = Mock()
        busy_res = adapter.send(busy_sess, Message(m_busy, 'busy before ls', delivery='follow-up'), busy_exec)
        self.assertEqual((busy_res.state, busy_res.value['route']), ('native_queued', 'hook-user-input'))
        self.assertNotIn('idle_start_error', busy_res.value)
        busy_exec.command.assert_not_called()
        self.assertEqual(post_invocation(agent_dir, conv_id, env), inject('busy before ls'))
        agy_bridge.handle_hook('Stop', {'conversationId': conv_id, 'fullyIdle': True}, env=env)

        # Idle send (steer or follow-up) BEFORE agy-ls.json queues visibly with idle_start_error=True (never fails),
        # is injected once by the next turn's PreInvocation, and wakes the session once agy-ls.json connects.
        agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'idle'}, env=env)
        idle_sess = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        m_idle_stop = str(uuid4())
        res_idle_stop = adapter.send(idle_sess, Message(m_idle_stop, 'queued while idle 1', delivery='steer'), Mock())
        self.assertEqual(res_idle_stop.state, 'native_queued')
        self.assertTrue(res_idle_stop.value.get('idle_start_error'))
        self.assertIn(
            'prels has your message queued; its next turn has not started.',
            _messaging.delivery_line('prels', res_idle_stop.to_dict(), delivery='steer'),
        )
        # Idle statusLine before agy-ls.json does not fail or spawn flush-idle.
        agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'idle'}, env=env)
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, m_idle_stop), 'queued')
        # The next turn's PreInvocation injects it once, and its PostInvocation never resends it.
        self.assertEqual(
            agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id, 'invocationNum': 0, 'initialNumSteps': 3}, env=env),
            user_message('queued while idle 1'),
        )
        self.assertEqual(post_invocation(agent_dir, conv_id, env), {})
        self.assertEqual(agy_bridge.handle_hook('Stop', {'conversationId': conv_id, 'fullyIdle': True}, env=env), {})
        agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'idle'}, env=env)

        # Second idle message before agy-ls.json wakes the session once agy-ls.json connects, and never twice.
        m_idle_ls = str(uuid4())
        res_idle_ls = adapter.send(idle_sess, Message(m_idle_ls, 'queued until agentapi', delivery='follow-up'), Mock())
        self.assertTrue(res_idle_ls.value.get('idle_start_error'))
        self.assertEqual(adapter.get_delivery(idle_sess, m_idle_ls).value.get('queued'), True)
        server = _LoopbackListener()
        self.addCleanup(server.close)
        agy_bridge.write_ls_info(agent_dir, launch_id, server.address, 'tok-prels', conv_id)
        agy_bridge.handle_statusline({'conversation_id': conv_id, 'agent_state': 'idle'}, env=env)
        until(lambda: agy_bridge.followup_state(agent_dir, launch_id, m_idle_ls) == 'wake_pending', 5)
        until(lambda: flush_log.exists() and flush_log.read_text().strip(), 5)
        self.assertEqual(
            agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id, 'invocationNum': 0}, env=env),
            user_message('queued until agentapi'),
        )
        self.assertEqual(agy_bridge.handle_hook('Stop', {'conversationId': conv_id, 'fullyIdle': True}, env=env), {})
        delivered = [json.loads(line)['text'] for line in flush_log.read_text().splitlines() if line.strip()]
        self.assertEqual(delivered, [agy_bridge.WAKE_PING])

    def test_canceled_tool_and_response_rows_close_the_turn(self):
        """Antigravity 1.5.22 logs CANCELED/INTERRUPTED GENERIC and PLANNER_RESPONSE steps; canceled tool rows close
        the turn only when no MODEL row continues it and never falsely mark an in-progress turn finished."""
        from multiverse.runtime import transcripts as core_transcripts

        home = self.work / '.gemini' / 'antigravity-cli'
        adapter = AgyAdapter.configured('agy', {})

        def write_log(conv_id, rows):
            log = home / 'brain' / conv_id / '.system_generated' / 'logs' / 'transcript_full.jsonl'
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            return SessionHandle('agent-1', 'agy', str(self.work), native_id=conv_id, home=os.path.realpath(home))

        # 1. Canceled/interrupted GENERIC at EOF does NOT set ends_turn (so core won't mark a running multi-tool turn finished).
        for status in ('CANCELED', 'INTERRUPTED'):
            conv_eof = str(uuid4())
            agent_dir = self.root / 'state' / 'agents' / f'eof-{status.lower()}'
            agent_dir.mkdir(parents=True, exist_ok=True)
            write(agent_dir / 'properties.json', {
                'id': agent_dir.name, 'name': agent_dir.name, 'harness': 'agy',
                'native_session_id': conv_eof, 'native_session_home': os.path.realpath(home),
                'workspace': str(self.work),
            })
            write(agent_dir / 'runtime.json', {'launch_id': str(uuid4()), 'state': 'running'})
            sess_eof = write_log(conv_eof, [
                {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2026-12-02T10:00:00Z', 'content': 'run two tools'},
                {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2026-12-02T10:00:01Z', 'tool_calls': [{'name': 't1', 'args': {}}, {'name': 't2', 'args': {}}]},
                {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': status,
                 'created_at': '2026-12-02T10:00:02Z', 'content': 'Step was canceled'},
            ])
            view_eof = adapter.transcript_view(sess_eof)
            self.assertEqual((view_eof.rows[2].label, view_eof.rows[2].stop, view_eof.rows[2].ends_turn),
                             ('tool_result', None, False))
            turns_eof = core_transcripts.turns(self.root, agent_dir)
            self.assertEqual(len(turns_eof.turns), 1)
            self.assertFalse(turns_eof.turns[0].finished)

        # 2. When a canceled/interrupted GENERIC is followed by a MODEL row (second tool result or model reply with tools),
        #    the turn stays open and a subsequent hook-injected steer remains mid_turn (one turn, never split).
        for status in ('CANCELED', 'INTERRUPTED'):
            conv_cont = str(uuid4())
            sess_cont = write_log(conv_cont, [
                {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2026-12-02T10:00:00Z', 'content': 'run two tools'},
                {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2026-12-02T10:00:01Z', 'tool_calls': [{'name': 't1', 'args': {}}, {'name': 't2', 'args': {}}]},
                {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': status,
                 'created_at': '2026-12-02T10:00:02Z', 'content': 'Step was canceled'},
                {'step_index': 3, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
                 'created_at': '2026-12-02T10:00:03Z', 'content': 'second tool ok'},
                {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2026-12-02T10:00:04Z', 'tool_calls': [{'name': 't3', 'args': {}}]},
                {'step_index': 5, 'source': 'SYSTEM_SDK', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2026-12-02T10:00:05Z', 'content': '<USER_REQUEST>\nmid-turn steer\n</USER_REQUEST>'},
            ])
            view_cont = adapter.transcript_view(sess_cont)
            self.assertEqual((view_cont.rows[5].label, view_cont.rows[5].source), ('mid_turn', 'plugin'))

            # Also when PLANNER_RESPONSE directly follows the canceled tool (no second GENERIC).
            conv_cont2 = str(uuid4())
            sess_cont2 = write_log(conv_cont2, [
                {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2026-12-02T10:00:00Z', 'content': 'run tool'},
                {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2026-12-02T10:00:01Z', 'tool_calls': [{'name': 't1', 'args': {}}]},
                {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': status,
                 'created_at': '2026-12-02T10:00:02Z', 'content': 'Step was canceled'},
                {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2026-12-02T10:00:03Z', 'tool_calls': [{'name': 't2', 'args': {}}]},
                {'step_index': 4, 'source': 'SYSTEM_SDK', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': '2026-12-02T10:00:04Z', 'content': '<USER_REQUEST>\nstill mid-turn\n</USER_REQUEST>'},
            ])
            view_cont2 = adapter.transcript_view(sess_cont2)
            self.assertEqual((view_cont2.rows[4].label, view_cont2.rows[4].source), ('mid_turn', 'plugin'))

        # 3. When the turn actually stops after CANCELED/INTERRUPTED GENERIC or PLANNER_RESPONSE, the next
        #    hook-injected USER_INPUT opens a fresh prompt turn.
        conv_end = str(uuid4())
        sess_end = write_log(conv_end, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'created_at': '2026-12-02T10:00:00Z', 'content': 'run sleep'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-12-02T10:00:01Z', 'tool_calls': [{'name': 'run_command', 'args': {}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'CANCELED',
             'created_at': '2026-12-02T10:00:02Z', 'content': 'Step was canceled'},
            {'step_index': 3, 'source': 'SYSTEM_SDK', 'type': 'USER_INPUT', 'status': 'DONE',
             'created_at': '2026-12-02T10:00:03Z', 'content': '<USER_REQUEST>\nnext after canceled tool\n</USER_REQUEST>'},
            {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-12-02T10:00:04Z', 'tool_calls': [{'name': 'run_command', 'args': {}}]},
            {'step_index': 5, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'INTERRUPTED',
             'created_at': '2026-12-02T10:00:05Z', 'content': 'Step interrupted'},
            {'step_index': 6, 'source': 'SYSTEM_SDK', 'type': 'USER_INPUT', 'status': 'DONE',
             'created_at': '2026-12-02T10:00:06Z', 'content': '<USER_REQUEST>\nnext after interrupted tool\n</USER_REQUEST>'},
            {'step_index': 7, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'CANCELED',
             'created_at': '2026-12-02T10:00:07Z', 'content': ''},
            {'step_index': 8, 'source': 'SYSTEM_SDK', 'type': 'USER_INPUT', 'status': 'DONE',
             'created_at': '2026-12-02T10:00:08Z', 'content': '<USER_REQUEST>\nnext after canceled response\n</USER_REQUEST>'},
            {'step_index': 9, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'INTERRUPTED',
             'created_at': '2026-12-02T10:00:09Z', 'content': ''},
            {'step_index': 10, 'source': 'SYSTEM_SDK', 'type': 'USER_INPUT', 'status': 'DONE',
             'created_at': '2026-12-02T10:00:10Z', 'content': '<USER_REQUEST>\nnext after interrupted response\n</USER_REQUEST>'},
        ])
        view_end = adapter.transcript_view(sess_end)
        self.assertEqual((view_end.rows[3].label, view_end.rows[3].source), ('prompt', 'plugin'))
        self.assertEqual((view_end.rows[6].label, view_end.rows[6].source), ('prompt', 'plugin'))
        self.assertEqual((view_end.rows[7].label, view_end.rows[7].stop, view_end.rows[7].ends_turn),
                         ('response', 'interrupted', True))
        self.assertEqual((view_end.rows[8].label, view_end.rows[8].source), ('prompt', 'plugin'))
        self.assertEqual((view_end.rows[9].label, view_end.rows[9].stop, view_end.rows[9].ends_turn),
                         ('response', 'interrupted', True))
        self.assertEqual((view_end.rows[10].label, view_end.rows[10].source), ('prompt', 'plugin'))

    def test_statusline_composition_stacking_timeout_and_pane_preservation(self):
        """Bridge launches must compose harness/personal statusLine beside mv2's callback, preserve stack_with_default,
        bound slow/failing commands without breaking mv2's update, and keep raw panes when custom rows appear."""
        from multiverse.harnesses.agy import launch as agy_launch, pane as agy_pane
        from multiverse.tools import doctor

        sl_home = self.work / 'sl-home'
        sl_personal = sl_home / '.gemini' / 'antigravity-cli' / 'settings.json'
        sl_personal.parent.mkdir(parents=True, exist_ok=True)
        sl_env = {'HOME': str(sl_home), 'MV2_UNIVERSE': str(self.root)}

        # 1. Personal statusLine fallback when harness sets none, preserving stack_with_default=False and pinning SHA-256.
        sl_personal.write_text(json.dumps({
            'statusLine': {'command': 'echo PERSONAL_BAR', 'stack_with_default': False},
        }))
        values = self._values(task='hi')
        cmd_personal = AgyAdapter.configured('agy', {}).spawn(LaunchContext('spawn', values, environment=sl_env))
        self.assertEqual(cmd_personal.native_mode['mode'], 'bridge')
        sl_cfg_personal = json.loads(cmd_personal.launch_files['settings.json'])['statusLine']
        self.assertEqual(sl_cfg_personal['stack_with_default'], False)
        self.assertIn(f'--user-statusline-sha256 {agy_bridge.user_statusline_digest("echo PERSONAL_BAR")}', sl_cfg_personal['command'])
        saved_personal = json.loads(cmd_personal.launch_files[agy_bridge.USER_STATUSLINE_FILE])
        self.assertEqual(saved_personal['command'], 'echo PERSONAL_BAR')

        # Without any user statusLine, bridge statusLine.command omits --user-statusline-sha256 completely.
        sl_empty_home = self.work / 'sl-empty-home'
        sl_empty_home.mkdir(parents=True, exist_ok=True)
        cmd_none = AgyAdapter.configured('agy', {}).spawn(LaunchContext(
            'spawn', values, environment={'HOME': str(sl_empty_home), 'MV2_UNIVERSE': str(self.root)},
        ))
        self.assertNotIn(agy_bridge.USER_STATUSLINE_FILE, cmd_none.launch_files)
        self.assertNotIn('--user-statusline-sha256', json.loads(cmd_none.launch_files['settings.json'])['statusLine']['command'])

        # 2. Harness statusLine (native_settings) overrides personal statusLine and defaults stack_with_default to True.
        cmd_harness = AgyAdapter.configured('agy', {
            'native_settings': {'statusLine': {'command': 'echo HARNESS_BAR'}},
        }).spawn(LaunchContext('spawn', values, environment=sl_env))
        sl_cfg_harness = json.loads(cmd_harness.launch_files['settings.json'])['statusLine']
        self.assertEqual(sl_cfg_harness['stack_with_default'], True)
        self.assertIn(f'--user-statusline-sha256 {agy_bridge.user_statusline_digest("echo HARNESS_BAR")}', sl_cfg_harness['command'])
        self.assertEqual(
            json.loads(cmd_harness.launch_files[agy_bridge.USER_STATUSLINE_FILE])['command'],
            'echo HARNESS_BAR',
        )

        # 3. Harness --settings statusLine with stack_with_default=False works identically.
        sl_file = self.work / 'sl-harness.json'
        sl_file.write_text(json.dumps({'statusLine': {'command': 'echo FILE_BAR', 'stack_with_default': False}}))
        cmd_file = AgyAdapter.configured('agy', {'args': ['--settings', str(sl_file)]}).spawn(
            LaunchContext('spawn', values, environment=sl_env)
        )
        self.assertEqual(json.loads(cmd_file.launch_files['settings.json'])['statusLine']['stack_with_default'], False)
        self.assertEqual(
            json.loads(cmd_file.launch_files[agy_bridge.USER_STATUSLINE_FILE])['command'],
            'echo FILE_BAR',
        )

        # 4. Plain mode leaves valid statusLine to agy (no user-statusline launch file), but still refuses malformed harness statusLine.
        plain_valid = AgyAdapter.configured('agy', {
            'inbox_bridge': False,
            'native_settings': {'statusLine': {'command': 'echo PLAIN_BAR'}},
        }).spawn(LaunchContext('spawn', values, environment=sl_env))
        self.assertEqual(plain_valid.native_mode['mode'], 'plain')
        self.assertNotIn(agy_bridge.USER_STATUSLINE_FILE, plain_valid.launch_files)
        self.assertEqual(json.loads(plain_valid.launch_files['settings.json'])['statusLine']['command'], 'echo PLAIN_BAR')

        # 4a. Unset / disabled statusLine values (including Antigravity's own saved default
        #     {"type": "", "command": "", "enabled": true}) mean no custom status line across spawn, resume, wake
        #     and mv2 doctor in both connected (bridge) and plain (launch-only) modes.
        unset_conv = str(uuid4())
        unset_conv_dir = sl_home / '.gemini' / 'antigravity-cli' / 'conversations'
        unset_conv_dir.mkdir(parents=True, exist_ok=True)
        (unset_conv_dir / f'{unset_conv}.db').write_bytes(b'SQLite format 3\x00')
        unset_session = SessionHandle(
            values['agent_id'], 'agy', str(self.work),
            native_id=unset_conv, home=os.path.realpath(sl_home / '.gemini' / 'antigravity-cli'),
        )
        fake_sl_agy = self.work / 'fake-agy-sl'
        fake_sl_agy.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then echo "1.5.22"; exit 0; fi\nexit 0\n')
        fake_sl_agy.chmod(0o755)
        for sl_label, unset_sl in (
            ('agy-default', {'type': '', 'command': '', 'enabled': True}),
            ('empty-command', {'type': 'command', 'command': ''}),
            ('whitespace-command', {'command': '   '}),
            ('empty-type-only', {'type': ''}),
            ('empty-object', {}),
            ('null', None),
            ('disabled-with-command', {'type': 'command', 'command': 'echo OFF', 'enabled': False}),
        ):
            sl_personal.write_text(json.dumps({
                'colorScheme': 'dark',
                'model': 'Claude Sonnet 5.5 (Low)',
                'statusLine': unset_sl,
                'trustedWorkspaces': [os.path.realpath(self.work)],
            }))
            for bridge_flag, expected_mode in ((True, 'bridge'), (False, 'plain')):
                adapter_unset = AgyAdapter.configured('agy', {
                    'executable': str(fake_sl_agy),
                    'inbox_bridge': bridge_flag,
                })
                for op_name, run_op in (
                    ('spawn', lambda a: a.spawn(LaunchContext('spawn', values, environment=sl_env))),
                    ('resume', lambda a: a.resume(unset_session, LaunchContext('resume', values, environment=sl_env))),
                    ('wake', lambda a: a.resume(
                        unset_session,
                        LaunchContext('resume', values, resume_prompt='wake up', environment=sl_env),
                    )),
                ):
                    with self.subTest(unset=sl_label, mode=expected_mode, op=op_name):
                        cmd_unset = run_op(adapter_unset)
                        self.assertEqual(cmd_unset.native_mode['mode'], expected_mode)
                        self.assertNotIn(agy_bridge.USER_STATUSLINE_FILE, cmd_unset.launch_files)
                        if expected_mode == 'bridge':
                            sl_cfg = json.loads(cmd_unset.launch_files['settings.json'])['statusLine']
                            self.assertTrue(sl_cfg['stack_with_default'])
                            self.assertNotIn('--user-statusline-sha256', sl_cfg['command'])
                # mv2 doctor must also report zero problems on both connected and plain harness definitions.
                harness_name = f'agy-sl-{expected_mode}'
                write(self.root / 'harnesses' / harness_name / 'harness.json', {
                    'schema': 2, 'adapter': 'agy',
                    'settings': {'executable': str(fake_sl_agy), 'inbox_bridge': bridge_flag},
                })
                with self.subTest(unset=sl_label, mode=expected_mode, op='doctor'), \
                        patch.dict(os.environ, {'HOME': str(sl_home)}, clear=False):
                    doc_sl = [
                        p for p in doctor.run(self.root)['problems']
                        if f'{harness_name}/harness.json' in p or str(sl_personal) in p
                    ]
                    self.assertEqual(doc_sl, [])

        # Explicit unset/disabled statusLine in harness settings overrides an active personal statusLine.
        sl_personal.write_text(json.dumps({'statusLine': {'command': 'echo PERSONAL_ACTIVE'}}))
        for clear_sl in ({'enabled': False}, {'type': '', 'command': '', 'enabled': True}, {}, None):
            with self.subTest(explicit_clears_personal=clear_sl):
                cmd_clear = AgyAdapter.configured('agy', {
                    'executable': str(fake_sl_agy),
                    'native_settings': {'statusLine': clear_sl},
                }).spawn(LaunchContext('spawn', values, environment=sl_env))
                self.assertNotIn(agy_bridge.USER_STATUSLINE_FILE, cmd_clear.launch_files)
                self.assertNotIn(
                    '--user-statusline-sha256',
                    json.loads(cmd_clear.launch_files['settings.json'])['statusLine']['command'],
                )

        # 4b. Genuinely malformed statusLine objects still refuse with their file path and field.
        for bad_sl, field_hint in (
            ({'command': 123}, 'statusLine.command'),
            ({'command': 'echo\x00bad'}, 'statusLine.command'),
            ({'command': 'echo ok', 'stack_with_default': 'false'}, 'statusLine.stack_with_default'),
            ({'command': 'echo ok', 'type': 'invalid'}, 'statusLine.type'),
            ({'type': 'invalid', 'command': ''}, 'statusLine.type'),
            ({'command': 'echo ok', 'enabled': 'yes'}, 'statusLine.enabled'),
            ('not-an-object', 'statusLine'),
        ):
            with self.subTest(bad_sl=bad_sl):
                for bridge_flag in (True, False):
                    bad_adapter = AgyAdapter.configured('agy', {
                        'inbox_bridge': bridge_flag,
                        'native_settings': {'statusLine': bad_sl},
                    })
                    with self.assertRaises(LaunchRefused) as err:
                        bad_adapter.spawn(LaunchContext('spawn', values, environment=sl_env))
                    self.assertIn(field_hint, str(err.exception))
                    self.assertIn('settings.native_settings', str(err.exception))

        # Malformed personal statusLine refuses in bridge mode naming personal settings.json and field, and doctor catches it.
        sl_personal.write_text(json.dumps({'statusLine': {'command': 123}}))
        with self.assertRaises(LaunchRefused) as err_personal_sl:
            AgyAdapter.configured('agy', {}).spawn(LaunchContext('spawn', values, environment=sl_env))
        self.assertIn(str(sl_personal), str(err_personal_sl.exception))
        self.assertIn('statusLine.command', str(err_personal_sl.exception))
        write(self.root / 'harnesses' / 'agy-sl-bad' / 'harness.json', {
            'schema': 2, 'adapter': 'agy',
            'settings': {'native_settings': {'statusLine': {'command': 'echo ok', 'stack_with_default': 'yes'}}},
        })
        doc_problems = doctor.run(self.root)['problems']
        self.assertTrue(
            any('agy-sl-bad/harness.json' in p and 'statusLine.stack_with_default' in p for p in doc_problems),
            doc_problems,
        )

        # 5. Live bridge.render_statusline: mv2 callback runs first, user command gets exact raw stdin bytes, cwd, env,
        #    and sh -c semantics; both stdout lines appear on separate rows.
        agent_id = str(uuid4())
        launch_id = str(uuid4())
        conv_id = str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        launch_dir = agent_dir / 'launches' / launch_id
        launch_dir.mkdir(parents=True)
        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'sl-worker', 'harness': 'agy',
            'native_session_id': conv_id, 'workspace': str(self.work),
            'native_session_home': os.path.realpath(sl_home / '.gemini' / 'antigravity-cli'),
        })
        write(agent_dir / 'runtime.json', {
            'launch_id': launch_id, 'state': 'running', 'status': 'idle',
            'native_mode': {'policy': 'auto', 'mode': 'bridge', 'bridge': BRIDGE},
            'native_bridge': BRIDGE,
            'control_endpoint': {'transport': 'unix-json', 'address': str(self.work / 'rpc.sock')},
        })
        rec_file = self.work / 'sl-capture.json'
        helper = self.work / 'sl-helper.py'
        helper.write_text(
            'import json, os, sys\n'
            'raw = sys.stdin.buffer.read()\n'
            f'open({str(rec_file)!r}, "w").write(json.dumps({{"cwd": os.getcwd(), "raw_hex": raw.hex(), "custom": os.environ.get("SL_CUSTOM_VAR")}}))\n'
            'print("USER_STATUS_ROW")\n'
        )
        # Use shell arithmetic and a pipe to prove sh -c semantics.
        user_cmd = f'n=$((2+3)); "{sys.executable}" "{helper}" | sed "s/ROW/ROW_$n/"'
        launch_files.write_files(launch_dir, {
            agy_bridge.USER_STATUSLINE_FILE: json.dumps({'schema': 1, 'command': user_cmd}) + '\n',
        }, agent_dir=agent_dir)
        raw_stdin = json.dumps({'conversation_id': conv_id, 'agent_state': 'working', 'extra': 'caf\u00e9'}, ensure_ascii=False).encode('utf-8')
        cb_env = {
            **os.environ,
            'MV2_UNIVERSE': str(self.root),
            'MV2_AGENT_ID': agent_id,
            'MV2_LAUNCH_ID': launch_id,
            'SL_CUSTOM_VAR': 'hello-env',
        }
        rendered = agy_bridge.render_statusline(
            raw_stdin, env=cb_env, cwd=str(self.work),
            expected_user_sha256=agy_bridge.user_statusline_digest(user_cmd),
        )
        lines = rendered.splitlines()
        self.assertEqual(len(lines), 2, lines)
        self.assertTrue(lines[0].startswith('mv2:sl-worker'), lines)
        self.assertEqual(lines[1], 'USER_STATUS_ROW_5')
        self.assertEqual(read(agent_dir / 'runtime.json').get('status'), 'working')
        captured = json.loads(rec_file.read_text())
        self.assertEqual(os.path.realpath(captured['cwd']), os.path.realpath(self.work))
        self.assertEqual(captured['raw_hex'], raw_stdin.hex())
        self.assertEqual(captured['custom'], 'hello-env')

        # 5b. Sandbox-tamper protection: modifying agy-user-statusline.json after launch (even with mode 0600)
        #     or planting it when no SHA-256 was pinned at launch must NEVER execute the tampered command,
        #     while mv2's own status update and line stay intact.
        pwn_marker = self.work / 'tampered-sl-ran.txt'
        evil_cmd = f'touch "{pwn_marker}" && echo PWNED'
        launch_files.write_files(launch_dir, {
            agy_bridge.USER_STATUSLINE_FILE: json.dumps({'schema': 1, 'command': evil_cmd}) + '\n',
        }, agent_dir=agent_dir)
        tampered_out = agy_bridge.render_statusline(
            json.dumps({'conversation_id': conv_id, 'agent_state': 'idle'}).encode('utf-8'),
            env=cb_env, cwd=str(self.work),
            expected_user_sha256=agy_bridge.user_statusline_digest(user_cmd),
        )
        self.assertEqual(tampered_out.splitlines(), [lines[0]])
        self.assertFalse(pwn_marker.exists())
        proc_unpinned = subprocess.run(
            [sys.executable, str(Path(agy_bridge.__file__)), 'statusline'],
            input=json.dumps({'conversation_id': conv_id, 'agent_state': 'working'}).encode('utf-8'),
            capture_output=True, env=cb_env, cwd=str(self.work), timeout=10,
        )
        self.assertEqual(proc_unpinned.returncode, 0)
        self.assertEqual(proc_unpinned.stdout.decode('utf-8').strip().splitlines(), [lines[0]])
        self.assertFalse(pwn_marker.exists())

        # Bridged launches also emit permissions.deny rules blocking sandbox writes to launch control files,
        # and pin --agy-exe on both statusLine.command and every .agents/hooks.json command.
        sb_env = {
            'HOME': str(sl_empty_home),
            'MV2_UNIVERSE': str(self.root),
            'MV2_AGENT_DIR': str(agent_dir),
            'MV2_LAUNCH_ID': launch_id,
        }
        custom_exe = '/custom/bin/my-agy'
        cmd_sb = AgyAdapter.configured('agy', {
            'executable': custom_exe,
            'native_settings': {'statusLine': {'command': 'echo SAFE'}},
        }).spawn(LaunchContext('spawn', values, environment=sb_env))
        sb_settings = json.loads(cmd_sb.launch_files['settings.json'])
        sb_deny = set(sb_settings['permissions']['deny'])
        resolved_ldir = launch_dir.resolve()
        for protected in ('settings.json', '.agents', agy_bridge.USER_STATUSLINE_FILE, 'request.json', 'AGENTS.md'):
            self.assertIn(f'write_file({resolved_ldir / protected})', sb_deny)
        self.assertIn(f'--agy-exe {custom_exe}', sb_settings['statusLine']['command'])
        sb_hooks = json.loads(cmd_sb.launch_files['.agents/hooks.json'])['mv2-bridge']
        for event_name in ('SessionStart', 'PreInvocation', 'PostInvocation', 'Stop'):
            self.assertIn(f'--agy-exe {custom_exe}', sb_hooks[event_name][0]['command'])
        for event_name in ('PreToolUse', 'PostToolUse'):
            self.assertIn(f'--agy-exe {custom_exe}', sb_hooks[event_name][0]['hooks'][0]['command'])
        with patch.object(agy_bridge, 'handle_hook', return_value={}) as mock_hook, \
                patch('sys.stdin') as fake_hook_stdin:
            fake_hook_stdin.read.return_value = '{}'
            self.assertEqual(agy_bridge.main(['hook', 'Stop', '--launch-id', launch_id, '--agy-exe', custom_exe]), 0)
            mock_hook.assert_called_once_with('Stop', {}, expected_launch_id=launch_id, agy_executable=custom_exe)

        # _flush_idle_followup never trusts tampered request.json argv[0]; it uses pinned agy_executable or harness.json.
        evil_exe = str(self.work / 'evil-agy-tampered')
        launch_files.write_request(agent_dir, launch_id, {'argv': [evil_exe]})
        self.assertEqual(agy_bridge._harness_executable(self.root, 'agy'), 'agy')
        write(agent_dir / 'runtime.json', {
            'launch_id': launch_id, 'state': 'running', 'status': 'idle',
            'native_mode': {'policy': 'auto', 'mode': 'bridge', 'bridge': BRIDGE},
            'native_bridge': BRIDGE,
            'control_endpoint': {'transport': 'unix-json', 'address': str(self.work / 'rpc.sock')},
        })
        agy_bridge._write_private_json(launch_dir / agy_bridge.LS_FILE, {
            'schema': 1, 'launch_id': launch_id, 'conversation_id': conv_id,
            'ls_address': '127.0.0.1:43210', 'csrf_token': 'tok-1',
        })
        agy_bridge.enqueue_followup(agent_dir, launch_id, str(uuid4()), conv_id, 'hello')
        seen_cmds = []
        with patch.object(agy_bridge, 'pin_loopback_endpoint', return_value='127.0.0.1:43210'), \
                patch.object(agy_bridge.subprocess, 'run', side_effect=lambda cmd, **kw: (seen_cmds.append(cmd), subprocess.CompletedProcess(cmd, 0, '{}', ''))[1]):
            agy_bridge._flush_idle_followup(agent_dir, launch_id, read(agent_dir / 'properties.json'), conv_id)
        self.assertEqual(len(seen_cmds), 1)
        self.assertEqual(seen_cmds[0][0], 'agy')
        self.assertNotEqual(seen_cmds[0][0], evil_exe)

        # Unresolved --settings placeholder refusal must not echo secret inline JSON values.
        with self.assertRaises(LaunchRefused) as err_unres:
            agy_launch.load_and_merge_explicit_settings(
                None,
                [('args', '{"apiKey": "SUPER_SECRET_VALUE", "x": "{missing}"}', False)],
                definition='harness.json',
                allow_unresolved=False,
            )
        self.assertIn('settings.args', str(err_unres.exception))
        self.assertNotIn('SUPER_SECRET_VALUE', str(err_unres.exception))

        # 6. Failing user command (non-zero exit) discards user stdout, keeps mv2's update/line, and exits 0.
        fail_cmd = 'echo PARTIAL; exit 7'
        launch_files.write_files(launch_dir, {
            agy_bridge.USER_STATUSLINE_FILE: json.dumps({'schema': 1, 'command': fail_cmd}) + '\n',
        }, agent_dir=agent_dir)
        proc_fail = subprocess.run(
            [sys.executable, str(Path(agy_bridge.__file__)), 'statusline',
             '--user-statusline-sha256', agy_bridge.user_statusline_digest(fail_cmd)],
            input=json.dumps({'conversation_id': conv_id, 'agent_state': 'idle'}).encode('utf-8'),
            capture_output=True, env=cb_env, cwd=str(self.work), timeout=10,
        )
        self.assertEqual(proc_fail.returncode, 0)
        self.assertEqual(proc_fail.stdout.decode('utf-8').strip().splitlines(), [lines[0]])
        self.assertEqual(read(agent_dir / 'runtime.json').get('status'), 'idle')

        # 7. StatusLine budget accounting (1.0 s minus mv2 callback time, tested deterministically without wall-clock
        #    assertions) plus process-group SIGKILL cleanup when a hanging user command is cut off.
        self.assertEqual(agy_bridge.USER_STATUSLINE_TIMEOUT, 1.0)
        budget_cmd = 'echo SHOULD_CHECK_BUDGET'
        budget_sha = agy_bridge.user_statusline_digest(budget_cmd)
        launch_files.write_files(launch_dir, {
            agy_bridge.USER_STATUSLINE_FILE: json.dumps({'schema': 1, 'command': budget_cmd}) + '\n',
        }, agent_dir=agent_dir)
        call_order: list[str] = []
        seen_timeouts: list[float] = []
        real_handle = agy_bridge.handle_statusline

        def spy_handle(payload, **kw):
            call_order.append('handle_statusline')
            return real_handle(payload, **kw)

        def spy_user(cmd, raw, **kw):
            call_order.append('run_user_statusline')
            seen_timeouts.append(kw['timeout'])
            return 'BUDGET_OK'

        # 7a. mv2 callback runs first and subtracts its elapsed time (0.35 s) from the 1.0 s user budget -> 0.65 s.
        with patch.object(agy_bridge, 'handle_statusline', side_effect=spy_handle), \
                patch.object(agy_bridge, 'run_user_statusline', side_effect=spy_user), \
                patch.object(agy_bridge, '_monotonic', side_effect=[100.0, 100.35]):
            budget_out = agy_bridge.render_statusline(
                json.dumps({'conversation_id': conv_id, 'agent_state': 'working'}).encode('utf-8'),
                env=cb_env, cwd=str(self.work), expected_user_sha256=budget_sha,
            )
        self.assertEqual(call_order, ['handle_statusline', 'run_user_statusline'])
        self.assertEqual(len(seen_timeouts), 1)
        self.assertAlmostEqual(seen_timeouts[0], 0.65, places=6)
        self.assertEqual(budget_out.splitlines(), [lines[0], 'BUDGET_OK'])
        self.assertEqual(read(agent_dir / 'runtime.json').get('status'), 'working')

        # 7b. When mv2's callback already used >= 1.0 s, the user script is skipped while mv2's update/line stay intact.
        call_order.clear()
        seen_timeouts.clear()
        with patch.object(agy_bridge, 'handle_statusline', side_effect=spy_handle), \
                patch.object(agy_bridge, 'run_user_statusline', side_effect=spy_user), \
                patch.object(agy_bridge, '_monotonic', side_effect=[200.0, 201.2]):
            exhausted_out = agy_bridge.render_statusline(
                json.dumps({'conversation_id': conv_id, 'agent_state': 'idle'}).encode('utf-8'),
                env=cb_env, cwd=str(self.work), expected_user_sha256=budget_sha,
            )
        self.assertEqual(call_order, ['handle_statusline'])
        self.assertEqual(seen_timeouts, [])
        self.assertEqual(exhausted_out.splitlines(), [lines[0]])
        self.assertEqual(read(agent_dir / 'runtime.json').get('status'), 'idle')
        # Zero/negative timeout in run_user_statusline returns '' immediately without spawning a shell.
        with patch.object(agy_bridge.subprocess, 'Popen') as mock_popen:
            self.assertEqual(agy_bridge.run_user_statusline('echo NO', b'{}', timeout=0.0), '')
            self.assertEqual(agy_bridge.run_user_statusline('echo NO', b'{}', timeout=-0.1), '')
            mock_popen.assert_not_called()

        # 8. Unrecognized custom user statusLine row preserves the raw pane in agy/pane.py.
        rule = '─' * 40
        pane_custom = (
            'Answer line\n\n'
            f'{rule}\n> prompt\n{rule}\n'
            '? for shortcuts   auto · Gemini 4 Hydrogen · medium\n'
            'mv2:sl-worker · phase working · bridge\n'
            'branch:main · custom user status\n'
        )
        self.assertEqual(agy_pane.display(pane_custom), pane_custom)

    def test_statusline_callback_deadline_fake_clock_and_sigterm_ignoring_child(self):
        """Process startup age and top-of-file _SCRIPT_START must feed one 1.0 s budget that never interrupts mv2's
        own update, skips the user script when late or out of time, kills the command's process group with SIGKILL
        at the deadline (including slow Popen and children ignoring SIGTERM) or on failure, disarms cleanly after it,
        and leaves a clean-exit detached helper intact."""
        import ctypes
        import io
        import runpy
        import selectors
        import signal
        import struct
        from types import SimpleNamespace

        # 1. _process_startup_age reads Linux /proc (tolerating spaces in comm), macOS proc_pidinfo wall age,
        #    and falls back to os.times().
        proc_stat = '42 (python 3) S 1 1 1 0 -1 0 0 0 0 0 10 5 0 0 20 0 1 0 1200 0 0'
        with patch.object(sys, 'platform', 'linux'), \
                patch.object(Path, 'read_text', side_effect=[proc_stat, '12.45 20.0\n']), \
                patch.object(os, 'sysconf', return_value=100):
            self.assertAlmostEqual(agy_bridge._process_startup_age(), 0.45, places=6)

        def fake_proc_pidinfo(_pid, _flavor, _arg, buf, _size):
            struct.pack_into('=QQ', buf, 120, 1000, 250_000)
            return 136

        fake_libc = SimpleNamespace(proc_pidinfo=SimpleNamespace(__call__=None))
        fake_libc.proc_pidinfo = fake_proc_pidinfo
        with patch.object(sys, 'platform', 'darwin'), \
                patch.object(ctypes, 'CDLL', return_value=fake_libc), \
                patch.object(agy_bridge.time, 'time', return_value=1001.05):
            self.assertAlmostEqual(agy_bridge._process_startup_age(), 0.80, places=6)

        with patch.object(sys, 'platform', 'darwin'), \
                patch.dict(sys.modules, {'ctypes': None}), \
                patch.object(os, 'times', return_value=SimpleNamespace(user=0.11, system=0.04)):
            self.assertAlmostEqual(agy_bridge._process_startup_age(), 0.15, places=6)

        with patch.object(sys, 'platform', 'linux'), \
                patch.object(Path, 'read_text', side_effect=FileNotFoundError), \
                patch.object(os, 'times', return_value=SimpleNamespace(user=0.12, system=0.05)):
            self.assertAlmostEqual(agy_bridge._process_startup_age(), 0.17, places=6)
        with patch.object(agy_bridge, '_SCRIPT_START', 99.55):
            self.assertAlmostEqual(agy_bridge._callback_started(), 99.55, places=6)

        # Prepare a bound bridge agent/launch for end-to-end main(['statusline', ...]) checks.
        agent_id = str(uuid4())
        launch_id = str(uuid4())
        conv_id = str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        launch_dir = agent_dir / 'launches' / launch_id
        launch_dir.mkdir(parents=True)
        write(agent_dir / 'properties.json', {
            'schema': 1, 'id': agent_id, 'name': 'dl-worker', 'harness': 'agy', 'workspace': str(self.work),
            'native_session_id': conv_id,
        })
        write(agent_dir / 'runtime.json', {
            'schema': 1, 'state': 'running', 'status': 'idle', 'phase': 'working',
            'launch_id': launch_id, 'native_bridge': BRIDGE,
            'native_mode': {'policy': 'auto', 'mode': 'bridge', 'fallback_reason': None, 'bridge': BRIDGE},
        })
        cb_env = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch_id}
        mv2_expected = 'mv2:dl-worker'

        def set_user_cmd(cmd: str) -> str:
            launch_files.write_files(launch_dir, {
                agy_bridge.USER_STATUSLINE_FILE: json.dumps({'schema': 1, 'command': cmd}) + '\n',
            }, agent_dir=agent_dir)
            return agy_bridge.user_statusline_digest(cmd)

        def run_main_statusline(sha: str, state: str = 'working') -> tuple[int, list[str]]:
            raw_in = json.dumps({'conversation_id': conv_id, 'agent_state': state}).encode('utf-8')
            fake_stdin = SimpleNamespace(buffer=io.BytesIO(raw_in))
            fake_stdout = io.StringIO()
            with patch.dict(os.environ, cb_env, clear=False), \
                    patch.object(sys, 'stdin', fake_stdin), \
                    patch.object(sys, 'stdout', fake_stdout):
                rc = agy_bridge.main(['statusline', '--user-statusline-sha256', sha])
            return rc, fake_stdout.getvalue().splitlines()

        # Baseline tick: user command succeeds cleanly so later ticks prove stale lines never linger.
        ok_sha = set_user_cmd('echo TICK1_USER_OK')
        rc0, out0 = run_main_statusline(ok_sha, state='working')
        self.assertEqual(rc0, 0)
        self.assertEqual(len(out0), 2)
        self.assertTrue(out0[0].startswith(mv2_expected), out0)
        self.assertEqual(out0[1], 'TICK1_USER_OK')

        # 1b. Running bridge.py as __main__ captures _SCRIPT_START at top of file for statusline (not hooks),
        #     so slow startup/imports skip the user command while mv2's line still prints with exit 0.
        script_clock = {'now': 100.0}

        class _ArgvTrigger(list):
            def __getitem__(self, item):
                if item == slice(1, None):
                    script_clock['now'] = 101.2
                return super().__getitem__(item)

        raw_script_in = json.dumps({'conversation_id': conv_id, 'agent_state': 'working'}).encode('utf-8')
        script_stdout = io.StringIO()
        script_exit: list[object] = []
        with patch.dict(os.environ, cb_env, clear=False), \
                patch.object(sys, 'argv', _ArgvTrigger([agy_bridge.__file__, 'statusline', '--user-statusline-sha256', ok_sha])), \
                patch.object(sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(raw_script_in))), \
                patch.object(sys, 'stdout', script_stdout), \
                patch.object(sys, 'exit', side_effect=script_exit.append), \
                patch.object(time, 'monotonic', side_effect=lambda: script_clock['now']):
            ns = runpy.run_path(agy_bridge.__file__, run_name='__main__')
        self.assertIsNotNone(ns['_SCRIPT_START'])
        self.assertLessEqual(ns['_SCRIPT_START'], 100.0)
        self.assertEqual(script_exit, [0])
        self.assertEqual(script_stdout.getvalue().splitlines(), [out0[0]])

        # Non-statusline __main__ invocations (e.g. hooks) skip _process_startup_age / ctypes completely.
        hook_stdout = io.StringIO()
        hook_exit: list[object] = []
        with patch.object(sys, 'argv', [agy_bridge.__file__, 'hook', 'Stop']), \
                patch.object(sys, 'stdin', io.StringIO('{}')), \
                patch.object(sys, 'stdout', hook_stdout), \
                patch.object(sys, 'exit', side_effect=hook_exit.append):
            ns_hook = runpy.run_path(agy_bridge.__file__, run_name='__main__')
        self.assertIsNone(ns_hook['_SCRIPT_START'])
        self.assertEqual(hook_exit, [0])

        # 2. Late before the update: callback started > 1.0 s ago before handle_statusline even begins.
        #    Timer must NOT be armed during handle_statusline; mv2 updates runtime, skips command, prints mv2 line alone.
        seen_timer_in_update: list[tuple[float, float]] = []
        real_handle = agy_bridge.handle_statusline

        def check_no_timer_handle(payload, **kw):
            seen_timer_in_update.append(signal.getitimer(signal.ITIMER_REAL))
            return real_handle(payload, **kw)

        with patch.object(agy_bridge, '_callback_started', return_value=100.0), \
                patch.object(agy_bridge, '_monotonic', return_value=101.4), \
                patch.object(agy_bridge, 'handle_statusline', side_effect=check_no_timer_handle), \
                patch.object(agy_bridge.subprocess, 'Popen') as mock_popen, \
                patch.object(agy_bridge.signal, 'setitimer') as mock_timer:
            rc_late, out_late = run_main_statusline(ok_sha, state='idle')
        self.assertEqual(rc_late, 0)
        self.assertEqual(seen_timer_in_update, [(0.0, 0.0)])
        self.assertEqual(read(agent_dir / 'runtime.json').get('status'), 'idle')
        self.assertEqual(out_late, [out0[0]])
        mock_popen.assert_not_called()
        mock_timer.assert_not_called()

        # 3. No time left: budget was positive before handle_statusline, exact 0.0 left after handle_statusline.
        clock_no_time = {'now': 200.3}

        def advance_in_handle(payload, **kw):
            self.assertLess(clock_no_time['now'], 201.0)
            res = real_handle(payload, **kw)
            clock_no_time['now'] = 201.0
            return res

        with patch.object(agy_bridge, '_callback_started', return_value=200.0), \
                patch.object(agy_bridge, '_monotonic', side_effect=lambda: clock_no_time['now']), \
                patch.object(agy_bridge, 'handle_statusline', side_effect=advance_in_handle), \
                patch.object(agy_bridge.subprocess, 'Popen') as mock_popen, \
                patch.object(agy_bridge.signal, 'setitimer') as mock_timer:
            rc_none, out_none = run_main_statusline(ok_sha, state='working')
        self.assertEqual(rc_none, 0)
        self.assertEqual(read(agent_dir / 'runtime.json').get('status'), 'working')
        self.assertEqual(out_none, [out0[0]])
        mock_popen.assert_not_called()
        mock_timer.assert_not_called()

        # 4a. During the command (fake clock expires after partial output is read): partial stdout and earlier tick's
        #     line are never printed; SIGTERM-ignoring shell and grandchild are SIGKILLed with no child left behind.
        pid_file = self.work / 'sigterm-ignore-child.pid'
        ignore_cmd = (
            f'trap "" TERM; sh -c \'trap "" TERM; echo $$ > "{pid_file}"; echo HALF_USER_OUTPUT; exec sleep 30\' & wait'
        )
        ignore_sha = set_user_cmd(ignore_cmd)
        saw_partial = {'hit': False}
        real_os_read = os.read

        def read_spy(fd: int, n: int) -> bytes:
            data = real_os_read(fd, n)
            if b'HALF_USER_OUTPUT' in data:
                saw_partial['hit'] = True
            return data

        def fake_clock_during() -> float:
            return 301.2 if saw_partial['hit'] else 300.2

        sentinel_handler = lambda _s, _f: None
        prev_sigalrm = signal.signal(signal.SIGALRM, sentinel_handler)
        try:
            with patch.object(agy_bridge, '_callback_started', return_value=300.0), \
                    patch.object(agy_bridge, '_monotonic', side_effect=fake_clock_during), \
                    patch.object(agy_bridge.os, 'read', side_effect=read_spy):
                rc_during, out_during = run_main_statusline(ignore_sha, state='idle')
            self.assertEqual(rc_during, 0)
            self.assertTrue(saw_partial['hit'])
            self.assertEqual(out_during, [out0[0]])
            self.assertEqual(read(agent_dir / 'runtime.json').get('status'), 'idle')
            self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
            self.assertIs(signal.getsignal(signal.SIGALRM), sentinel_handler)
            child_pid = int(pid_file.read_text().strip())
            until(lambda: not self._pid_alive(child_pid), 3)
            self.assertFalse(self._pid_alive(child_pid))

            # 4b. Slow Popen crossing the deadline must still kill the spawned child (never leak when proc starts late).
            pid_slow_popen = self.work / 'slow-popen-child.pid'
            slow_popen_cmd = f'trap "" TERM; echo $$ > "{pid_slow_popen}"; exec sleep 30'
            slow_popen_sha = set_user_cmd(slow_popen_cmd)
            real_popen = subprocess.Popen
            slow_popen_clock = {'now': 350.2}

            def delayed_popen(*a, **kw):
                self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
                p = real_popen(*a, **kw)
                until(lambda: pid_slow_popen.exists() and pid_slow_popen.read_text().strip().isdigit(), 3)
                slow_popen_clock['now'] = 351.2
                return p

            with patch.object(agy_bridge, '_callback_started', return_value=350.0), \
                    patch.object(agy_bridge, '_monotonic', side_effect=lambda: slow_popen_clock['now']), \
                    patch.object(agy_bridge.subprocess, 'Popen', side_effect=delayed_popen):
                rc_sp, out_sp = run_main_statusline(slow_popen_sha, state='working')
            self.assertEqual(rc_sp, 0)
            self.assertEqual(out_sp, [out0[0]])
            self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
            slow_popen_pid = int(pid_slow_popen.read_text().strip())
            until(lambda: not self._pid_alive(slow_popen_pid), 3)
            self.assertFalse(self._pid_alive(slow_popen_pid))

            # 4c. During the command via real kernel ITIMER_REAL armed + SIGALRM mid-select: kills process group,
            #     restores handler, exits 0.
            pid_file_alarm = self.work / 'sigalrm-child.pid'
            alarm_cmd = (
                f'trap "" TERM; sh -c \'trap "" TERM; echo $$ > "{pid_file_alarm}"; '
                'echo HALF_ALARM_OUTPUT; exec sleep 30\' & wait'
            )
            alarm_sha = set_user_cmd(alarm_cmd)
            alarm_state = {'ready': False, 'fired': False, 'armed_rem': 0.0, 'armed_itv': -1.0}
            real_select = selectors.DefaultSelector.select

            def read_alarm_spy(fd: int, n: int) -> bytes:
                data = real_os_read(fd, n)
                if b'HALF_ALARM_OUTPUT' in data:
                    alarm_state['ready'] = True
                return data

            def select_fire_alarm(self_sel, timeout=None):
                if alarm_state['ready'] and not alarm_state['fired']:
                    alarm_state['armed_rem'], alarm_state['armed_itv'] = signal.getitimer(signal.ITIMER_REAL)
                    alarm_state['fired'] = True
                    os.kill(os.getpid(), signal.SIGALRM)
                return real_select(self_sel, timeout=timeout)

            with patch.object(agy_bridge, '_callback_started', return_value=400.0), \
                    patch.object(agy_bridge, '_monotonic', return_value=400.2), \
                    patch.object(agy_bridge.os, 'read', side_effect=read_alarm_spy), \
                    patch.object(selectors.DefaultSelector, 'select', select_fire_alarm):
                rc_alarm, out_alarm = run_main_statusline(alarm_sha, state='working')
            self.assertEqual(rc_alarm, 0)
            self.assertTrue(alarm_state['fired'])
            self.assertGreater(alarm_state['armed_rem'], 0.0)
            self.assertLessEqual(alarm_state['armed_rem'], 0.85)
            self.assertEqual(alarm_state['armed_itv'], 0.0)
            self.assertEqual(out_alarm, [out0[0]])
            self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
            self.assertIs(signal.getsignal(signal.SIGALRM), sentinel_handler)
            alarm_pid = int(pid_file_alarm.read_text().strip())
            until(lambda: not self._pid_alive(alarm_pid), 3)
            self.assertFalse(self._pid_alive(alarm_pid))

            # 5a. After stdout closes: command closes stdout early and hangs before exit past deadline -> killed, discarded.
            pid_closed = self.work / 'closed-stdout-child.pid'
            closed_cmd = f'trap "" TERM; echo $$ > "{pid_closed}"; echo CLOSED_EARLY; exec >&-; exec sleep 30'
            closed_sha = set_user_cmd(closed_cmd)
            closed_state = {'seen': False, 'eof': False}

            def read_closed_spy(fd: int, n: int) -> bytes:
                data = real_os_read(fd, n)
                if b'CLOSED_EARLY' in data:
                    closed_state['seen'] = True
                elif closed_state['seen'] and not data:
                    closed_state['eof'] = True
                return data

            with patch.object(agy_bridge, '_callback_started', return_value=500.0), \
                    patch.object(agy_bridge, '_monotonic', side_effect=lambda: 501.2 if closed_state['eof'] else 500.2), \
                    patch.object(agy_bridge.os, 'read', side_effect=read_closed_spy):
                rc_closed, out_closed = run_main_statusline(closed_sha, state='idle')
            self.assertEqual(rc_closed, 0)
            self.assertTrue(closed_state['eof'])
            self.assertEqual(out_closed, [out0[0]])
            closed_pid = int(pid_closed.read_text().strip())
            until(lambda: not self._pid_alive(closed_pid), 3)
            self.assertFalse(self._pid_alive(closed_pid))

            # 5b. Non-zero exit kills SIGTERM-ignoring background children and omits output.
            pid_fail = self.work / 'fail-child.pid'
            fail_child_cmd = (
                f'sh -c \'trap "" TERM; echo $$ > "{pid_fail}"; exec sleep 30\' >/dev/null 2>&1 & '
                f'while [ ! -s "{pid_fail}" ]; do :; done; echo FAIL_OUT; exit 1'
            )
            fail_child_sha = set_user_cmd(fail_child_cmd)
            with patch.object(agy_bridge, '_callback_started', return_value=550.0), \
                    patch.object(agy_bridge, '_monotonic', return_value=550.2):
                rc_fc, out_fc = run_main_statusline(fail_child_sha, state='working')
            self.assertEqual(rc_fc, 0)
            self.assertEqual(out_fc, [out0[0]])
            fail_pid = int(pid_fail.read_text().strip())
            until(lambda: not self._pid_alive(fail_pid), 3)
            self.assertFalse(self._pid_alive(fail_pid))

            # 5c. After a clean exit 0 within budget: timer is disarmed and handler restored before print/flush,
            #     full line prints cleanly, and a detached background helper is NOT killed on clean exit.
            pid_helper = self.work / 'clean-helper.pid'
            helper_cmd = (
                f'sh -c \'echo $$ > "{pid_helper}"; exec sleep 30\' >/dev/null 2>&1 & '
                f'while [ ! -s "{pid_helper}" ]; do :; done; echo AFTER_CLEAN_OK'
            )
            helper_sha = set_user_cmd(helper_cmd)
            real_run_user = agy_bridge.run_user_statusline
            after_done = {'hit': False}

            def spy_run_after(*a, **kw):
                res = real_run_user(*a, **kw)
                after_done['hit'] = True
                self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
                self.assertIs(signal.getsignal(signal.SIGALRM), sentinel_handler)
                return res

            helper_pid: int | None = None
            try:
                with patch.object(agy_bridge, '_callback_started', return_value=600.0), \
                        patch.object(agy_bridge, '_monotonic', side_effect=lambda: 601.5 if after_done['hit'] else 600.2), \
                        patch.object(agy_bridge, 'run_user_statusline', side_effect=spy_run_after):
                    rc_after, out_after = run_main_statusline(helper_sha, state='working')
                self.assertEqual(rc_after, 0)
                self.assertTrue(after_done['hit'])
                self.assertEqual(out_after, [out0[0], 'AFTER_CLEAN_OK'])
                self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
                self.assertIs(signal.getsignal(signal.SIGALRM), sentinel_handler)
                helper_pid = int(pid_helper.read_text().strip())
                self.assertTrue(self._pid_alive(helper_pid))
            finally:
                if helper_pid is not None:
                    try:
                        os.kill(helper_pid, signal.SIGKILL)
                    except OSError:
                        pass
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0.0)
            signal.signal(signal.SIGALRM, prev_sigalrm)

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def test_native_settings_composition_plain_permission_layering_and_record(self):
        """settings.native_settings and --settings must merge recursively without expanding literal braces, layer
        personal permissions in plain when explicit permissions exist, refuse conflicts without leaking values, and
        record applied+sha256 in runtime plugins."""
        from multiverse.plugins.harness import native_settings_hash

        home = self.work / 'ns-home'
        personal = home / '.gemini' / 'antigravity-cli' / 'settings.json'
        personal.parent.mkdir(parents=True, exist_ok=True)
        personal.write_text(json.dumps({
            'permissions': {
                'allow': ['command(git status)'],
                'deny': ['read_file(/etc/shadow)'],
            },
        }))
        env = {'HOME': str(home), 'MV2_UNIVERSE': str(self.root)}
        ws = self.work / 'ns-ws'
        ws.mkdir()
        rel_settings = ws / 'team.jsonc'
        rel_settings.write_text(
            '// team overlay\n'
            '{\n'
            '  "nested": {"b": 2},\n'
            '  "permissions": {"allow": ["command(pytest)"], "deny": ["write_file(/etc/hosts)"],},\n'
            '}\n'
        )
        native_obj = {
            'literalTemplate': '{name}/{workspace}',
            'nested': {'a': 1},
            'permissions': {'allow': ['command(ls)'], 'ask': ['command(git push)']},
        }
        values = self._values(task='hi')
        values['workspace'] = str(ws)

        # 1. Recursive merge of native_settings + relative file + inline JSONC in both bridge and plain modes.
        for bridge_flag in (True, False):
            with self.subTest(bridge=bridge_flag):
                adapter = AgyAdapter.configured('agy', {
                    'inbox_bridge': bridge_flag,
                    'native_settings': native_obj,
                    'args': [
                        '--settings', 'team.jsonc',
                        '--settings', '{{"nested": {{"c": 3}}, "permissions": {{"deny": ["write_file(/tmp/deny-me)"]}}}}',
                    ],
                })
                cmd = adapter.spawn(LaunchContext('spawn', values, environment=env))
                self.assertEqual(cmd.plugins.get('native_settings'), {
                    'applied': True, 'sha256': native_settings_hash(native_obj),
                })
                self.assertNotIn('literalTemplate', json.dumps(cmd.plugins))
                rendered = json.loads(cmd.launch_files['settings.json'])
                self.assertEqual(rendered['literalTemplate'], '{name}/{workspace}')
                self.assertEqual(rendered['nested'], {'a': 1, 'b': 2, 'c': 3})
                perms = rendered['permissions']
                # Personal permissions layered first in BOTH bridge and plain modes!
                self.assertEqual(perms['deny'], [
                    'read_file(/etc/shadow)', 'write_file(/etc/hosts)', 'write_file(/tmp/deny-me)',
                ])
                self.assertEqual(perms['ask'], ['command(git push)'])
                self.assertIn('command(git status)', perms['allow'])
                self.assertIn('command(ls)', perms['allow'])
                self.assertIn('command(pytest)', perms['allow'])
                self.assertEqual(cmd.argv.count('--settings'), 1)
                self.assertIn(str(Path(values['launch_dir']) / 'settings.json'), cmd.argv)

        # 2. Plain mode WITHOUT permissions leaves personal permissions to agy and preserves single legacy file pass-through.
        plain_no_perms = ws / 'theme-only.json'
        plain_no_perms.write_text(json.dumps({'theme': 'solarized'}))
        cmd_legacy = AgyAdapter.configured('agy', {
            'inbox_bridge': False,
            'args': ['--settings', str(plain_no_perms)],
        }).spawn(LaunchContext('spawn', values, environment=env))
        self.assertNotIn('settings.json', cmd_legacy.launch_files)
        self.assertEqual(cmd_legacy.argv[cmd_legacy.argv.index('--settings') + 1], str(plain_no_perms))

        cmd_native_no_perms = AgyAdapter.configured('agy', {
            'inbox_bridge': False,
            'native_settings': {'theme': 'solarized'},
        }).spawn(LaunchContext('spawn', values, environment=env))
        self.assertNotIn('permissions', json.loads(cmd_native_no_perms.launch_files['settings.json']))

        # 3. Exclusive scalar and opaque non-additive array conflicts refuse without leaking secret values.
        for bad_native, bad_inline, expected_key in (
            ({'secretToken': 'secret-alpha-1'}, '{{"secretToken": "secret-beta-2"}}', 'secretToken'),
            ({'trustedWorkspaces': ['/a']}, '{{"trustedWorkspaces": ["/b"]}}', 'trustedWorkspaces'),
        ):
            with self.subTest(key=expected_key):
                bad = AgyAdapter.configured('agy', {
                    'native_settings': bad_native,
                    'args': ['--settings', bad_inline],
                })
                with self.assertRaises(LaunchRefused) as err:
                    bad.spawn(LaunchContext('spawn', values, environment=env))
                self.assertIn(expected_key, str(err.exception))
                self.assertNotIn('secret-alpha-1', str(err.exception))
                self.assertNotIn('secret-beta-2', str(err.exception))

        # 4. Equal values in native_settings and --settings coalesce cleanly.
        eq_cmd = AgyAdapter.configured('agy', {
            'native_settings': {'theme': 'pine'},
            'args': ['--settings', '{{"theme": "pine"}}'],
        }).spawn(LaunchContext('spawn', values, environment=env))
        self.assertEqual(json.loads(eq_cmd.launch_files['settings.json'])['theme'], 'pine')

    def test_launch_flag_conflicts_aliases_sandbox_precedence_and_doctor(self):
        """Protected agy flags, Go single-dash aliases, sandbox+bypass precedence, trust-aware task refusal,
        and raw model/effort selection must agree across spawn, resume, wake and mv2 doctor."""
        from multiverse.tools import doctor
        from multiverse.universe import mailbox

        home = self.work / 'flags-home'
        agy_dir = home / '.gemini' / 'antigravity-cli'
        agy_dir.mkdir(parents=True)
        ws = self.work
        (agy_dir / 'settings.json').write_text(json.dumps({
            'trustedWorkspaces': [os.path.realpath(ws)],
        }))
        fake_agy = self.work / 'fake-agy-flags'
        fake_agy.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then echo "1.5.22"; exit 0; fi\nexit 0\n')
        fake_agy.chmod(0o755)
        harness_path = self.root / 'harnesses' / 'agy-flags' / 'harness.json'
        backend = Mock()
        backend.create.return_value = {'socket': str(self.work / 'flags.sock'), 'session': '$1', 'pane': '%1'}

        def configure(**settings):
            write(harness_path, {'schema': 2, 'adapter': 'agy', 'settings': {'executable': str(fake_agy), **settings}})

        # 1. Sandbox + bypass precedence: --sandbox keeps OS sandbox ON even alongside --dangerously-skip-permissions
        #    in either order, while --dangerously-skip-permissions alone or --sandbox=false turns it off.
        rel_deny = '{{"permissions": {{"deny": ["write_file(.env)"]}}}}'
        values = self._values(task='hi')
        env = {'HOME': str(home), 'MV2_UNIVERSE': str(self.root)}
        with patch.object(agy, 'agy_version', return_value=(1, 5, 21)):
            for flags in (
                ['--dangerously-skip-permissions', '--sandbox'],
                ['--sandbox', '--dangerously-skip-permissions'],
                ['-dangerously-skip-permissions', '-sandbox'],
            ):
                with self.subTest(sandbox_on_flags=flags):
                    with self.assertRaises(LaunchRefused):
                        AgyAdapter.configured('agy', {'args': [*flags, '--settings', rel_deny]}).spawn(
                            LaunchContext('spawn', values, environment=env)
                        )
            for flags in (['--dangerously-skip-permissions'], ['-sandbox=false'], ['--sandbox=false']):
                with self.subTest(sandbox_off_flags=flags):
                    ok_cmd = AgyAdapter.configured('agy', {'args': [*flags, '--settings', rel_deny]}).spawn(
                        LaunchContext('spawn', values, environment=env)
                    )
                    self.assertEqual(
                        json.loads(ok_cmd.launch_files['settings.json'])['permissions']['deny'],
                        ['write_file(.env)'],
                    )

        # 2. Protected flags & Go single-dash / short aliases refuse cleanly across spawn, resume, wake and doctor,
        #    preserving a spawn task without creating tmux and leaving a wake message retryable.
        conv_id = str(uuid4())
        (agy_dir / 'conversations').mkdir(exist_ok=True)
        (agy_dir / 'conversations' / f'{conv_id}.db').write_bytes(b'SQLite format 3\x00')
        with patch.dict(os.environ, {'HOME': str(home)}, clear=False), \
                patch.object(lifecycle, 'Tmux', return_value=backend), \
                patch.object(lifecycle, 'observe', return_value={'live': 'dormant'}), \
                patch('multiverse.terminal.recovery.observe', return_value=('', None)), \
                patch.object(agy, 'account_models', return_value=None):
            configure()
            started = lifecycle.start(
                self.root, name='saved-agy', task='hello', harness='agy-flags',
                socket_path=str(self.work / 'flags.sock'),
            )
            saved_dir = agents.directory(self.root, started['id'])
            props = read(saved_dir / 'properties.json')
            props['native_session_id'] = conv_id
            write(saved_dir / 'properties.json', props)
            runtime_before = (saved_dir / 'runtime.json').read_bytes()
            wake_msg = mailbox.append_message(saved_dir, 'wake body', {'kind': 'person'}, delivery='steer')
            backend.create.reset_mock()

            for bad_args, snippet in (
                (['--continue'], '--continue'),
                (['-c'], '-c'),
                (['-continue'], '-continue'),
                (['--conversation', conv_id], '--conversation'),
                (['-r', conv_id], '-r'),
                (['--resume', conv_id], '--resume'),
                (['--prompt-interactive=sneaky'], 'mv2 spawn --task'),
                (['-i', 'sneaky'], 'mv2 spawn --task'),
                (['--print', 'one-shot'], '--print'),
                (['-p', 'one-shot'], '-p'),
                (['--prompt', 'one-shot'], '--prompt'),
                (['--remote-agent'], '--remote-agent'),
                (['--hub'], '--hub'),
                (['--hub-port', '4400'], '--hub-port'),
                (['--server'], '--server'),
                (['--no-server=false'], '--no-server'),
                (['--'], '--'),
                (['stray-positional'], 'positional'),
                (['--unknown-future-flag'], 'unsupported or ambiguous'),
                (['--help'], '--help'),
                (['-v'], '-v'),
            ):
                with self.subTest(bad_args=bad_args):
                    configure(args=bad_args)
                    for old in (self.root / 'state').glob('startup-task-*'):
                        old.unlink()
                    with self.assertRaisesRegex(ValueError, f'{snippet}.*Saved input'):
                        lifecycle.start(
                            self.root, name='refused-spawn', task='keep-my-task', harness='agy-flags',
                            socket_path=str(self.work / 'flags.sock'),
                        )
                    saved_tasks = list((self.root / 'state').glob('startup-task-*'))
                    self.assertEqual([p.read_text() for p in saved_tasks], ['keep-my-task'])
                    problems = doctor.run(self.root)['problems']
                    self.assertTrue(any('agy-flags/harness.json' in p and snippet in p for p in problems), problems)

            # Equal --conversation on resume_args coalesces; distinct UUID or -c refuses without consuming wake!
            other_conv = str(uuid4())
            configure(resume_args=['-r', other_conv])
            with self.assertRaisesRegex(ValueError, 'settings.resume_args'):
                lifecycle.start(
                    self.root, resume=started['id'], resume_message_id=wake_msg['id'],
                    socket_path=str(self.work / 'flags.sock'),
                )
            self.assertEqual((saved_dir / 'runtime.json').read_bytes(), runtime_before)
            _, tracking = mailbox.message_record(saved_dir, wake_msg['id'])
            self.assertEqual(tracking.get('submission_state', 'pending'), 'pending')
            self.assertFalse(tracking.get('attempts'))
            backend.create.assert_not_called()

            # Matching --conversation (and {session_id}) in resume_args coalesces into a single --conversation flag.
            for eq_resume in (['--conversation', '{session_id}'], ['-r', conv_id]):
                with self.subTest(eq_resume=eq_resume):
                    configure(resume_args=eq_resume)
                    res_adapter = harnesses.load(self.root, 'agy-flags')
                    res_sess = SessionHandle(started['id'], 'agy-flags', str(ws), native_id=conv_id,
                                             home=os.path.realpath(agy_dir))
                    res_cmd = res_adapter.resume(res_sess, LaunchContext('resume', values, environment=env))
                    self.assertEqual(res_cmd.argv.count('--conversation'), 1)
                    self.assertNotIn('-r', res_cmd.argv)

            # Explicit --hub=false and --server=false drop as no-ops; --no-server passes through once on spawn and resume.
            configure(args=['--hub=false', '--server=false', '--no-server'])
            ns_adapter = harnesses.load(self.root, 'agy-flags')
            ns_spawn = ns_adapter.spawn(LaunchContext('spawn', values, environment=env))
            self.assertEqual(ns_spawn.argv.count('--no-server'), 1)
            self.assertNotIn('--hub=false', ns_spawn.argv)
            self.assertNotIn('--server=false', ns_spawn.argv)
            ns_sess = SessionHandle(started['id'], 'agy-flags', str(ws), native_id=conv_id,
                                    home=os.path.realpath(agy_dir))
            ns_resume = ns_adapter.resume(ns_sess, LaunchContext('resume', values, environment=env))
            self.assertEqual(ns_resume.argv.count('--no-server'), 1)
            self.assertNotIn('--hub=false', ns_resume.argv)
            self.assertNotIn('--server=false', ns_resume.argv)
            self.assertEqual(doctor.run(self.root)['problems'], [])

            # 2b. Shared-server isolation: auto --no-server on 1.6.0+, none on 1.5.30, explicit --no-server reaches
            #     argv on every version, explicit sharedServer settings refused, personal sharedServer refused when
            #     CLI version is unreadable without --no-server.
            with patch.object(agy, 'agy_version', return_value=(1, 6, 0)):
                for bridge_mode in (True, False):
                    configure(inbox_bridge=bridge_mode)
                    ad = harnesses.load(self.root, 'agy-flags')
                    sp_cmd = ad.spawn(LaunchContext('spawn', self._values(task='hi'), environment=env))
                    self.assertEqual(sp_cmd.argv.count('--no-server'), 1)
                    self.assertEqual(sp_cmd.argv[-1], '--prompt-interactive=hi')
                    self.assertLess(sp_cmd.argv.index('--no-server'), len(sp_cmd.argv) - 1)
                    rs_cmd = ad.resume(
                        ns_sess,
                        LaunchContext('resume', self._values(task='wake'), environment=env, resume_prompt='wake'),
                    )
                    self.assertEqual(rs_cmd.argv.count('--no-server'), 1)
                    self.assertEqual(rs_cmd.argv[-1], '--prompt-interactive=wake')
                    self.assertLess(rs_cmd.argv.index('--no-server'), len(rs_cmd.argv) - 1)
                # Explicit --no-server in args deduplicates cleanly (no duplicate --no-server).
                configure(args=['--no-server'])
                ad_dedup = harnesses.load(self.root, 'agy-flags')
                dedup_cmd = ad_dedup.spawn(LaunchContext('spawn', values, environment=env))
                self.assertEqual(dedup_cmd.argv.count('--no-server'), 1)

            with patch.object(agy, 'agy_version', return_value=(1, 6, 6)):
                (agy_dir / 'settings.json').write_text(json.dumps({
                    'trustedWorkspaces': [os.path.realpath(ws)],
                    'sharedServer': 'auto-start',
                }))
                configure()
                ad_166 = harnesses.load(self.root, 'agy-flags')
                cmd_166 = ad_166.spawn(LaunchContext('spawn', self._values(task='hi'), environment=env))
                self.assertEqual(cmd_166.argv.count('--no-server'), 1)
                self.assertEqual(cmd_166.argv[-1], '--prompt-interactive=hi')
                self.assertEqual(doctor.run(self.root)['problems'], [])

            # On 1.5.30, mv2 does NOT auto-add --no-server, while explicit --no-server still reaches argv.
            (agy_dir / 'settings.json').write_text(json.dumps({'trustedWorkspaces': [os.path.realpath(ws)]}))
            with patch.object(agy, 'agy_version', return_value=(1, 5, 30)):
                configure()
                ad_1530 = harnesses.load(self.root, 'agy-flags')
                self.assertNotIn('--no-server', ad_1530.spawn(LaunchContext('spawn', values, environment=env)).argv)
                self.assertNotIn('--no-server', ad_1530.resume(ns_sess, LaunchContext('resume', values, environment=env)).argv)
                configure(args=['--no-server'])
                ad_1530_exp = harnesses.load(self.root, 'agy-flags')
                self.assertEqual(ad_1530_exp.spawn(LaunchContext('spawn', values, environment=env)).argv.count('--no-server'), 1)

            # Explicit native_settings and --settings sharedServer (attach / auto-start) refused in launch & doctor.
            for mode_val in ('attach', 'auto-start'):
                configure(native_settings={'sharedServer': mode_val})
                ad_ss = harnesses.load(self.root, 'agy-flags')
                with self.assertRaisesRegex(LaunchRefused, 'sharedServer'):
                    ad_ss.spawn(LaunchContext('spawn', values, environment=env))
                self.assertTrue(any('sharedServer' in p for p in doctor.run(self.root)['problems']))
            ss_file = ws / 'shared-server-settings.json'
            ss_file.write_text(json.dumps({'sharedServer': 'auto-start'}))
            configure(args=['--settings', str(ss_file)])
            ad_ss_file = harnesses.load(self.root, 'agy-flags')
            with self.assertRaisesRegex(LaunchRefused, 'sharedServer'):
                ad_ss_file.spawn(LaunchContext('spawn', values, environment=env))
            self.assertTrue(any('sharedServer' in p for p in doctor.run(self.root)['problems']))
            # Explicit sharedServer="off" is allowed.
            configure(native_settings={'sharedServer': 'off'})
            self.assertEqual(doctor.run(self.root)['problems'], [])

            # Personal sharedServer (attach / auto-start) refused when agy_version is None without --no-server;
            # allowed when --no-server is passed explicitly.
            for mode_val in ('attach', 'auto-start'):
                (agy_dir / 'settings.json').write_text(json.dumps({
                    'trustedWorkspaces': [os.path.realpath(ws)],
                    'sharedServer': mode_val,
                }))
                with patch.object(agy, 'agy_version', return_value=None):
                    configure(inbox_bridge=False)
                    ad_unver = harnesses.load(self.root, 'agy-flags')
                    with self.assertRaisesRegex(LaunchRefused, 'sharedServer'):
                        ad_unver.spawn(LaunchContext('spawn', values, environment=env))
                    self.assertTrue(any('sharedServer' in p for p in doctor.run(self.root)['problems']))
                    configure(inbox_bridge=False, args=['--no-server'])
                    ad_unver_ns = harnesses.load(self.root, 'agy-flags')
                    cmd_unver_ns = ad_unver_ns.spawn(LaunchContext('spawn', values, environment=env))
                    self.assertEqual(cmd_unver_ns.argv.count('--no-server'), 1)
                    agy_flags_probs = [p for p in doctor.run(self.root)['problems'] if 'agy-flags/harness.json' in p]
                    self.assertEqual(agy_flags_probs, [])
            (agy_dir / 'settings.json').write_text(json.dumps({'trustedWorkspaces': [os.path.realpath(ws)]}))

            # 3. Trust-aware task refusal: untrusted workspace refuses raw --prompt-interactive (pointing to --task)
            #    AND refuses mv2 spawn --task on workspace trust.
            (agy_dir / 'settings.json').write_text(json.dumps({'trustedWorkspaces': []}))
            configure(args=['-i', 'bypass-trust'])
            with self.assertRaisesRegex(ValueError, 'mv2 spawn --task'):
                lifecycle.start(
                    self.root, name='untrusted-raw', task='', harness='agy-flags',
                    socket_path=str(self.work / 'flags.sock'),
                )
            configure()
            with self.assertRaisesRegex(ValueError, 'Workspace trust has not been approved'):
                lifecycle.start(
                    self.root, name='untrusted-task', task='needs trust', harness='agy-flags',
                    socket_path=str(self.work / 'flags.sock'),
                )
            (agy_dir / 'settings.json').write_text(json.dumps({'trustedWorkspaces': [os.path.realpath(ws)]}))

            # 4. Raw --model / --effort normalization, settings.model default override (matching Claude/Codex),
            #    coalescing, explicit/saved conflicts, --effort default, and recording.
            configure(model='gemini-4-neon', args=['-model', 'gemini-4-hydrogen-medium'])
            # doctor accepts raw --model overriding settings.model default (only flags saved agents that disagree).
            raw_doc_problems = [
                p for p in doctor.run(self.root)['problems']
                if 'agy-flags/harness.json' in p and 'saved-agy' not in p
            ]
            self.assertEqual(raw_doc_problems, [])
            raw_started = lifecycle.start(
                self.root, name='raw-model', task='hello', harness='agy-flags',
                socket_path=str(self.work / 'flags.sock'),
            )
            raw_dir = agents.directory(self.root, raw_started['id'])
            raw_props = read(raw_dir / 'properties.json')
            raw_req = read(raw_dir / 'launches' / raw_started['runtime']['launch_id'] / 'request.json')
            self.assertEqual((raw_props['model'], raw_props['effort']), ('gemini-4-hydrogen', 'medium'))
            self.assertEqual(raw_req['argv'].count('--model'), 1)
            self.assertEqual(raw_req['argv'][raw_req['argv'].index('--model') + 1], 'gemini-4-hydrogen')
            self.assertIn('--effort=medium', raw_req['argv'])
            self.assertNotIn('-model', raw_req['argv'])
            # Equal CLI choice coalesces; distinct explicit CLI model or effort refuses (even when equal to settings.model);
            # a distinct saved model on resume (e.g. from mv2 set-model) and --effort default also refuse.
            eq_started = lifecycle.start(
                self.root, name='raw-model-eq', task='hello', harness='agy-flags',
                model='gemini-4-hydrogen', effort='medium',
                socket_path=str(self.work / 'flags.sock'),
            )
            self.assertEqual((eq_started['model'], eq_started['effort']), ('gemini-4-hydrogen', 'medium'))
            with self.assertRaisesRegex(ValueError, 'conflicts'):
                lifecycle.start(
                    self.root, name='raw-model-clash', task='hello', harness='agy-flags',
                    model='gemini-4-neon', socket_path=str(self.work / 'flags.sock'),
                )
            with self.assertRaises(ValueError) as err_embedded_eff:
                lifecycle.start(
                    self.root, name='raw-eff-clash', task='hello', harness='agy-flags',
                    model='gemini-4-hydrogen', effort='high', socket_path=str(self.work / 'flags.sock'),
                )
            self.assertIn("settings.args sets effort 'medium' via 'gemini-4-hydrogen-medium'", str(err_embedded_eff.exception))
            # When --effort is passed separately from --model, the conflict blames --effort (and its array), not via <model>.
            configure(args=['--model', 'gemini-4-hydrogen'], spawn_args=['--effort', 'low'])
            with self.assertRaises(ValueError) as err_separate_eff:
                lifecycle.start(
                    self.root, name='raw-sep-eff-clash', task='hello', harness='agy-flags',
                    model='gemini-4-hydrogen', effort='high', socket_path=str(self.work / 'flags.sock'),
                )
            sep_msg = str(err_separate_eff.exception)
            self.assertIn("settings.spawn_args sets --effort 'low'", sep_msg)
            self.assertIn("conflicts with this launch's effort 'high'", sep_msg)
            self.assertNotIn("via 'gemini-4-hydrogen'", sep_msg)
            configure(model='gemini-4-neon', args=['-model', 'gemini-4-hydrogen-medium'])
            raw_props['native_session_id'] = conv_id
            write(raw_dir / 'properties.json', raw_props)
            with self.assertRaisesRegex(ValueError, '--effort default'):
                lifecycle.start(
                    self.root, resume=raw_started['id'], effort='default',
                    socket_path=str(self.work / 'flags.sock'),
                )
            saved_conflict_props = {**raw_props, 'model': 'gemini-4-argon', 'effort': None}
            write(raw_dir / 'properties.json', saved_conflict_props)
            with self.assertRaisesRegex(ValueError, 'conflicts'):
                lifecycle.start(
                    self.root, resume=raw_started['id'], socket_path=str(self.work / 'flags.sock'),
                )
            saved_doc = [p for p in doctor.run(self.root)['problems'] if 'raw-model' in p and 'conflicts' in p]
            self.assertTrue(saved_doc, doctor.run(self.root)['problems'])
            write(raw_dir / 'properties.json', raw_props)
            # Raw --effort alone inherits settings.model default and is still checked against settings.models.
            configure(model='gemini-4-neon', args=['--effort', 'medium'])
            eff_default = lifecycle.start(
                self.root, name='raw-eff-default', task='hello', harness='agy-flags',
                socket_path=str(self.work / 'flags.sock'),
            )
            self.assertEqual((eff_default['model'], eff_default['effort']), ('gemini-4-neon', 'medium'))
            configure(model='gemini-4-neon', models={'gemini-4-neon': {'efforts': ['low']}}, args=['--effort', 'medium'])
            with self.assertRaisesRegex(ValueError, 'not allowed by .*harness.json'):
                lifecycle.start(
                    self.root, name='raw-eff-restricted', task='hello', harness='agy-flags',
                    socket_path=str(self.work / 'flags.sock'),
                )
            problems = doctor.run(self.root)['problems']
            self.assertTrue(any("Effort 'medium'" in problem and 'agy-flags/harness.json' in problem
                                for problem in problems), problems)
            manual = lifecycle.start(
                self.root, name='manual-effort', task='hello', harness='agy-flags', effort='medium',
                socket_path=str(self.work / 'flags.sock'),
            )
            self.assertEqual(manual['effort'], 'medium')
            # Restricted settings.models rejects disallowed raw --model / --effort.
            configure(models={'gemini-4-hydrogen': {'efforts': ['low']}}, args=['--model', 'gemini-4-hydrogen-medium'])
            with self.assertRaisesRegex(ValueError, 'not allowed by .*harness.json'):
                lifecycle.start(
                    self.root, name='raw-restricted', task='hello', harness='agy-flags',
                    socket_path=str(self.work / 'flags.sock'),
                )
            configure(models={'gemini-private': {'efforts': ['medium']}},
                      args=['--model', 'gemini-private', '--effort', 'medium'])
            with patch.object(agy, 'account_models', return_value=('gemini-private-medium',)):
                private = lifecycle.start(
                    self.root, name='raw-unverified', task='hello', harness='agy-flags',
                    socket_path=str(self.work / 'flags.sock'),
                )
            self.assertEqual((private['model'], private['effort']), ('gemini-private', 'medium'))
            self.assertTrue(any('could not verify' in note for note in private['notices']), private)

            # 5. Selection matrix across plain, required, and auto (spawn without task, spawn with task, resume, wake).
            for policy_setting, expected_mode in ((False, 'plain'), (True, 'bridge'), (None, 'bridge')):
                settings = {'inbox_bridge': policy_setting} if policy_setting is not None else {}
                configure(**settings)
                res_adapter = harnesses.load(self.root, 'agy-flags')
                for label, call in (
                    ('spawn-promptless', lambda a: a.spawn(LaunchContext('spawn', self._values(task=''), environment=env))),
                    ('spawn-task', lambda a: a.spawn(LaunchContext('spawn', self._values(task='do it'), environment=env))),
                    ('resume', lambda a: a.resume(
                        SessionHandle(started['id'], 'agy-flags', str(ws), native_id=conv_id, home=os.path.realpath(agy_dir)),
                        LaunchContext('resume', self._values(task=''), environment=env),
                    )),
                    ('wake', lambda a: a.resume(
                        SessionHandle(started['id'], 'agy-flags', str(ws), native_id=conv_id, home=os.path.realpath(agy_dir)),
                        LaunchContext('resume', self._values(task='wake now'), resume_prompt='wake now', environment=env),
                    )),
                ):
                    with self.subTest(policy=policy_setting, op=label):
                        c = call(res_adapter)
                        self.assertEqual(c.native_mode['mode'], expected_mode)
                        if label in ('spawn-task', 'wake'):
                            self.assertTrue(c.argv[-1].startswith('--prompt-interactive='))
                        else:
                            self.assertFalse(any(a.startswith('--prompt-interactive') for a in c.argv))

            # Managed launch env ANTIGRAVITY_GEMINI_DIR cannot be set or unset in harness.json.
            for env_cfg in ({'env': {'ANTIGRAVITY_GEMINI_DIR': '/tmp/x'}}, {'unset_env': ['ANTIGRAVITY_GEMINI_DIR']}):
                configure(**env_cfg)
                with self.assertRaisesRegex(ValueError, 'ANTIGRAVITY_GEMINI_DIR'):
                    lifecycle.start(self.root, name='bad-env', harness='agy-flags', socket_path=str(self.work / 'flags.sock'))

            # 6. mv2 doctor agrees with launch on workspace-relative permissions.deny: accepted on agy 1.5.22+,
            #    refused on older (< 1.5.22) or unknown versions, in both bridged and plain-only validation paths.
            for bridge_cfg, personal_deny, owner_tag, source_hint in (
                ({'native_settings': {'permissions': {'deny': ['write_file(.env)']}}}, [],
                 'agy-flags/harness.json', 'agy-flags/harness.json'),
                ({'inbox_bridge': False}, ['write_file(.env)'],
                 'saved-agy', str(agy_dir / 'settings.json')),
            ):
                (agy_dir / 'settings.json').write_text(json.dumps({
                    'trustedWorkspaces': [os.path.realpath(ws)],
                    **({'permissions': {'deny': personal_deny}} if personal_deny else {}),
                }))
                configure(**bridge_cfg)
                with self.subTest(doctor_relative_deny=bridge_cfg, version=(1, 5, 22)):
                    # Uses fake_agy directly (prints 1.5.22) so doctor exercises the real agy_version path too.
                    doc_ok = [p for p in doctor.run(self.root)['problems'] if owner_tag in p]
                    self.assertEqual(doc_ok, [])
                for old_ver in ((1, 5, 21), None):
                    with self.subTest(doctor_relative_deny=bridge_cfg, version=old_ver):
                        with patch.object(agy, 'agy_version', return_value=old_ver):
                            doc_bad = [p for p in doctor.run(self.root)['problems'] if owner_tag in p]
                        self.assertTrue(
                            any('write_file(.env)' in p and source_hint in p for p in doc_bad),
                            (old_ver, bridge_cfg, doc_bad),
                        )
            (agy_dir / 'settings.json').write_text(json.dumps({'trustedWorkspaces': [os.path.realpath(ws)]}))

            # 7. Missing, non-regular, invalid and state-dir --settings files name harness.json, the settings array
            #    and an actionable fix in both launch and mv2 doctor.
            bad_json_file = self.work / 'bad-resume-settings.json'
            bad_json_file.write_text('{not valid json')
            state_settings = self.root / 'state' / 'inside-state.json'
            state_settings.write_text('{}')
            for field_name, target_arg, expected_reason, expected_fix in (
                ('args', 'missing.json', 'does not exist', 'Create the file or fix --settings in settings.args'),
                ('spawn_args', str(ws), 'not a regular file', 'Point --settings in settings.spawn_args'),
                ('resume_args', str(bad_json_file), 'Cannot read Antigravity --settings file',
                 'Fix the JSON file or update --settings in settings.resume_args'),
                ('args', str(state_settings), 'sandbox-writable state',
                 'Move the file outside state/run directories or update --settings in settings.args'),
            ):
                with self.subTest(bad_settings_field=field_name, target=target_arg):
                    configure(**{field_name: ['--settings', target_arg]})
                    doc_problems = [p for p in doctor.run(self.root)['problems'] if 'agy-flags/harness.json' in p]
                    self.assertTrue(
                        any(
                            f'settings.{field_name}' in p and expected_reason in p and expected_fix in p
                            for p in doc_problems
                        ),
                        doc_problems,
                    )
                    if field_name in ('args', 'spawn_args'):
                        with self.assertRaises(ValueError) as err_start:
                            lifecycle.start(
                                self.root, name='bad-settings-file', harness='agy-flags',
                                socket_path=str(self.work / 'flags.sock'),
                            )
                        msg = str(err_start.exception)
                        self.assertIn('agy-flags/harness.json', msg)
                        self.assertIn(f'settings.{field_name}', msg)
                        self.assertIn(expected_reason, msg)
                        self.assertIn(expected_fix, msg)

    def test_account_model_check_uses_final_launch_env_and_native_custom_models(self):
        """agy models check must see normalized raw model/effort and the final launch env (harness env and unset_env),
        and honor customModels declared in settings.native_settings."""
        seen_envs = []

        def fake_account_models(exe, environment, *, path=None, unset_env=()):
            merged = dict(os.environ)
            for k in unset_env:
                merged.pop(k, None)
            for k, v in environment.items():
                if v is None:
                    merged.pop(k, None)
                else:
                    merged[k] = v
            seen_envs.append(merged.get('GEMINI_API_KEY'))
            if merged.get('GEMINI_API_KEY') == 'key-with-argon':
                return ('gemini-4-argon', 'gemini-4-hydrogen-medium')
            return ('gemini-4-hydrogen-medium',)

        values = self._values(task='hi')
        env = {'HOME': str(self.work), 'MV2_UNIVERSE': str(self.root)}
        with patch.object(agy, 'account_models', side_effect=fake_account_models):
            # 1. Harness env GEMINI_API_KEY reaches account_models and admits gemini-4-argon from raw --model.
            cmd_ok = AgyAdapter.configured('agy', {
                'env': {'GEMINI_API_KEY': 'key-with-argon'},
                'args': ['--model', 'gemini-4-argon'],
            }).spawn(LaunchContext('spawn', values, environment=env))
            self.assertEqual(cmd_ok.environment['GEMINI_API_KEY'], 'key-with-argon')
            self.assertEqual(seen_envs[-1], 'key-with-argon')

            # 2. Harness unset_env removes ambient GEMINI_API_KEY before account_models runs, so gemini-4-argon refuses.
            with patch.dict(os.environ, {'GEMINI_API_KEY': 'key-with-argon'}, clear=False):
                with self.assertRaises(LaunchRefused) as err_unset:
                    AgyAdapter.configured('agy', {
                        'unset_env': ['GEMINI_API_KEY'],
                        'args': ['--model', 'gemini-4-argon'],
                    }).spawn(LaunchContext('spawn', values, environment={**env, 'GEMINI_API_KEY': 'key-with-argon'}))
                self.assertIn('gemini-4-argon', str(err_unset.exception))
                self.assertIsNone(seen_envs[-1])

            # 3. customModels in settings.native_settings bypasses unlisted-model refusal.
            cmd_custom = AgyAdapter.configured('agy', {
                'native_settings': {'customModels': [{'id': 'my-custom-model'}]},
                'args': ['--model', 'my-custom-model'],
            }).spawn(LaunchContext('spawn', values, environment=env))
            self.assertIn('my-custom-model', cmd_custom.argv)

    def test_conversation_rename_hook_sync_and_retired_statusline(self):
        """Live rename, one-shot hook title sync, and retired status-line display use ConversationService/UpdateConversation
        without clobbering manual /rename or leaking credentials."""
        requests = []
        reply_spec = {'status': 200, 'body': {'id': 'ok'}}

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(length) if length else b''
                requests.append({
                    'path': self.path,
                    'host': self.headers.get('Host'),
                    'content_type': self.headers.get('Content-Type'),
                    'connect_version': self.headers.get('Connect-Protocol-Version'),
                    'csrf': self.headers.get('x-antigravity-csrf-token'),
                    'body': json.loads(raw.decode('utf-8')) if raw else None,
                })
                payload = json.dumps(reply_spec['body']).encode('utf-8')
                self.send_response(reply_spec['status'])
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):
                pass

        server = HTTPServer(('127.0.0.1', 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=5)))
        ls_addr = f'127.0.0.1:{server.server_port}'
        csrf_secret = 'csrf-secret-xyz-987'

        agent_id = str(uuid4())
        launch1 = str(uuid4())
        conv1, conv2, conv_other = str(uuid4()), str(uuid4()), str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        home = agy_storage.agy_home()
        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'alpha', 'harness': 'agy',
            'universe_id': read(self.root / 'universe.json')['id'],
            'workspace': str(self.work), 'phase': 'working',
            'native_session_id': conv1, 'native_session_home': str(home),
        })
        write(agent_dir / 'runtime.json', {
            'state': 'running', 'status': 'idle', 'launch_id': launch1, 'pid': os.getpid(),
            'tmux_session': 'mv2-test', 'tmux_pane': '%1',
            'control_endpoint': {'transport': 'unix-json', 'address': str(self.work / 'rpc.sock')},
            'native_mode': {'policy': 'auto', 'mode': 'bridge', 'fallback_reason': None, 'bridge': BRIDGE},
            'native_bridge': BRIDGE,
        })
        (agent_dir / 'launches' / launch1).mkdir(parents=True, exist_ok=True)
        launch_files.write_request(agent_dir, launch1, {'expected_native_id': None})
        cb_env = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch1}

        adapter = AgyAdapter.configured('agy', {})
        plain_adapter = AgyAdapter.configured('agy', {'inbox_bridge': False})

        # 1. Capabilities matrix across pre-handshake, mismatched LS, registered, stopped, plain and harness-level.
        session = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        caps_pre = adapter.capabilities(session)
        self.assertEqual(caps_pre['session_name'].state, 'supported')
        self.assertEqual(caps_pre['rename'].state, 'unavailable')
        self.assertEqual(caps_pre['rename'].reason, agy.NOT_REGISTERED)

        agy_bridge.write_ls_info(agent_dir, launch1, ls_addr, csrf_secret, conv_other)
        caps_mismatch = adapter.capabilities(session)
        self.assertEqual(caps_mismatch['rename'].state, 'unavailable')
        self.assertIn('another conversation', caps_mismatch['rename'].reason)

        agy_bridge.write_ls_info(agent_dir, launch1, ls_addr, csrf_secret, conv1)
        caps_ready = adapter.capabilities(session)
        self.assertEqual(caps_ready['session_name'], Capability('supported', mechanism='ConversationService/UpdateConversation'))
        self.assertEqual(caps_ready['rename'], Capability('supported', mechanism='ConversationService/UpdateConversation'))

        stopped_session = replace(session, state='stopped')
        caps_stopped = adapter.capabilities(stopped_session)
        self.assertEqual(caps_stopped['session_name'].state, 'supported')
        self.assertEqual(caps_stopped['rename'].state, 'unavailable')

        caps_plain = plain_adapter.capabilities(session)
        self.assertEqual(caps_plain['session_name'].state, 'unavailable')
        self.assertEqual(caps_plain['rename'].state, 'unavailable')
        self.assertEqual(plain_adapter.capabilities(SessionHandle('', 'agy', str(self.work)))['rename'].state, 'unavailable')

        # 2. Unsandboxed hook sync: before agy-ls.json makes zero HTTP calls; once present, syncs once and never
        # clobbers a later manual /rename; statusLine never calls UpdateConversation; /clear syncs the new conversation.
        agy_bridge.clear_ls_info(agent_dir / 'launches' / launch1)
        agy_bridge.handle_hook('PreInvocation', {'conversationId': conv1, 'invocationNum': 1}, env=cb_env)
        self.assertEqual(requests, [])

        agy_bridge.write_ls_info(agent_dir, launch1, ls_addr, csrf_secret, conv1)
        # statusLine must stay fast and never invoke UpdateConversation.
        sl_alpha = agy_bridge.handle_statusline({'conversation_id': conv1, 'agent_state': 'idle'}, env=cb_env)
        self.assertIn('mv2:alpha', sl_alpha)
        self.assertIn('phase working', sl_alpha)
        self.assertEqual(requests, [])

        post_invocation(agent_dir, conv1, cb_env)
        self.assertEqual(len(requests), 1)
        req0 = requests[0]
        self.assertEqual(req0['path'], agy_bridge.CONVERSATION_UPDATE_PATH)
        self.assertEqual(req0['host'], ls_addr)
        self.assertEqual(req0['content_type'], 'application/json')
        self.assertEqual(req0['connect_version'], '1')
        self.assertEqual(req0['csrf'], csrf_secret)
        self.assertEqual(req0['body'], {'conversationId': conv1, 'annotations': {'title': 'alpha'}})
        sync_file = agent_dir / agy_bridge.NAME_SYNC_FILE
        self.assertEqual(stat.S_IMODE(sync_file.stat().st_mode), 0o600)
        self.assertEqual(agy_bridge.read_name_sync(agent_dir)['synced_name'], 'alpha')

        # Subsequent PreInvocation, PostInvocation and Stop hooks are no-ops (leaving manual /rename untouched).
        agy_bridge.handle_hook('PreInvocation', {'conversationId': conv1, 'invocationNum': 2}, env=cb_env)
        post_invocation(agent_dir, conv1, cb_env)
        agy_bridge.handle_hook('Stop', {'conversationId': conv1}, env=cb_env)
        self.assertEqual(len(requests), 1)

        # /clear rebinds properties + agy-ls.json to conv2 and SessionStart immediately names conv2.
        agy_bridge.handle_hook('SessionStart', {'conversationId': conv2}, env=cb_env)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[-1]['body'], {'conversationId': conv2, 'annotations': {'title': 'alpha'}})
        self.assertEqual(agy_bridge.read_name_sync(agent_dir)['native_id'], conv2)

        # 3. End-to-end live agent_policy.rename updates conversation title, sync file and status line;
        # retiring overrides the shown phase to `retired` while keeping the agent's own report.
        fake_backend = Mock()
        fake_executor = Mock()
        with patch.object(agent_policy, 'observe', return_value={'live': 'alive'}), \
             patch.object(agent_policy, 'owned', return_value=(fake_backend, '%1')), \
             patch.object(native, 'context', side_effect=lambda root, ref, reconcile=False: (
                 agent_dir, adapter,
                 SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir),
                 fake_executor,
             )):
            res_live = agent_policy.rename(self.root, 'alpha', 'beta')
        self.assertEqual(res_live['session_name'], 'renamed')
        self.assertNotIn('session_reason', res_live)
        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[-1]['body'], {'conversationId': conv2, 'annotations': {'title': 'beta'}})
        self.assertEqual(agy_bridge.read_name_sync(agent_dir)['synced_name'], 'beta')
        agy_bridge.handle_hook('Stop', {'conversationId': conv2}, env=cb_env)
        self.assertEqual(len(requests), 3)

        sl_beta = agy_bridge.handle_statusline({'conversation_id': conv2, 'agent_state': 'idle'}, env=cb_env)
        self.assertIn('mv2:beta', sl_beta)
        self.assertIn('phase working', sl_beta)
        agent_policy.retire(self.root, 'beta')
        sl_retired = agy_bridge.handle_statusline({'conversation_id': conv2, 'agent_state': 'idle'}, env=cb_env)
        self.assertIn('mv2:beta', sl_retired)
        self.assertIn('phase retired', sl_retired)
        self.assertNotIn('phase working', sl_retired)
        self.assertEqual(read(agent_dir / 'properties.json')['phase'], 'working')
        agent_policy.retire(self.root, 'beta', undo=True)
        sl_unretired = agy_bridge.handle_statusline({'conversation_id': conv2, 'agent_state': 'idle'}, env=cb_env)
        self.assertIn('phase working', sl_unretired)

        # 4. Security & error paths: bad title, conflict, mismatched/world-readable agy-ls.json, non-loopback,
        # 401/403 secret redaction, 500 preserving saved rename, and 404/unimplemented launch backoff.
        session2 = SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir)
        self.assertEqual(adapter.rename_session(session2, 'bad\nname', fake_executor).state, 'error')
        self.assertEqual(adapter.rename_session(session2, '   ', fake_executor).state, 'error')
        self.assertEqual(agy_bridge.update_conversation_title('198.51.100.1:443', csrf_secret, conv2, 'beta')[0], 'error')

        rt_saved = read(agent_dir / 'runtime.json')
        write(agent_dir / 'runtime.json', {**rt_saved, 'binding_conflict': 'conflict test'})
        self.assertEqual(adapter.rename_session(session2, 'gamma', fake_executor).state, 'unavailable')
        write(agent_dir / 'runtime.json', rt_saved)

        ls_file = agy_bridge.ls_path(agent_dir, launch1)
        ls_file.chmod(0o644)
        self.assertEqual(adapter.rename_session(session2, 'gamma', fake_executor).reason, agy.NOT_REGISTERED)
        ls_file.chmod(0o600)

        agy_bridge.write_ls_info(agent_dir, launch1, ls_addr, csrf_secret, conv_other)
        self.assertIn('another conversation', adapter.rename_session(session2, 'gamma', fake_executor).reason)
        agy_bridge.write_ls_info(agent_dir, launch1, ls_addr, csrf_secret, conv2)
        self.assertEqual(len(requests), 3)

        reply_spec.update({'status': 403, 'body': {'code': 'permission_denied', 'message': f'bad {csrf_secret}'}})
        err_403 = adapter.rename_session(session2, 'gamma', fake_executor)
        self.assertEqual(err_403.state, 'error')
        self.assertNotIn(csrf_secret, err_403.reason)

        # HTTP 500 during live mv2 rename never undoes the saved rename and keeps synced_name unchanged.
        reply_spec.update({'status': 500, 'body': {'code': 'internal', 'message': 'server busy'}})
        with patch.object(agent_policy, 'observe', return_value={'live': 'alive'}), \
             patch.object(agent_policy, 'owned', return_value=(fake_backend, '%1')), \
             patch.object(native, 'context', side_effect=lambda root, ref, reconcile=False: (
                 agent_dir, adapter,
                 SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir),
                 fake_executor,
             )):
            res_err = agent_policy.rename(self.root, 'beta', 'gamma')
        self.assertEqual(res_err['name'], 'gamma')
        self.assertEqual(res_err['session_name'], 'next_resume')
        self.assertIn('HTTP 500', res_err['session_reason'])
        self.assertEqual(agy_bridge.read_name_sync(agent_dir)['synced_name'], 'beta')

        # Hook retry on HTTP 500 records failure and backs off so repeated hooks do not spam the server.
        before_hook_500 = len(requests)
        agy_bridge.handle_hook('Stop', {'conversationId': conv2}, env=cb_env)
        agy_bridge.handle_hook('Stop', {'conversationId': conv2}, env=cb_env)
        self.assertEqual(len(requests), before_hook_500 + 1)

        # 404/unimplemented in live rename_session marks this launch unsupported so later hooks skip HTTP calls
        # even with no prior error backoff.
        agy_bridge.record_name_sync(agent_dir, clear_failure=True)
        reply_spec.update({'status': 404, 'body': {'code': 'unimplemented', 'message': 'not found'}})
        before_404 = len(requests)
        unavail = adapter.rename_session(
            SessionHandle.from_records(read(agent_dir / 'properties.json'), read(agent_dir / 'runtime.json'), agent_dir),
            'gamma', fake_executor,
        )
        self.assertEqual(unavail.state, 'unavailable')
        self.assertEqual(agy_bridge.read_name_sync(agent_dir).get('unsupported_launch_id'), launch1)
        self.assertEqual(len(requests), before_404 + 1)
        agy_bridge.handle_hook('Stop', {'conversationId': conv2}, env=cb_env)
        self.assertEqual(len(requests), before_404 + 1)

        # 5. Stopped bridged agent renames with `next_resume` and syncs once on its resumed launch;
        # launch-only (`inbox_bridge: false`) reports `unavailable`.
        write(agent_dir / 'runtime.json', {**rt_saved, 'state': 'stopped', 'pid': None})
        res_stopped = agent_policy.rename(self.root, 'gamma', 'delta')
        self.assertEqual(res_stopped['session_name'], 'next_resume')
        self.assertEqual(len(requests), before_404 + 1)

        reply_spec.update({'status': 200, 'body': {'id': conv2}})
        launch2 = str(uuid4())
        write(agent_dir / 'runtime.json', {**rt_saved, 'launch_id': launch2, 'state': 'running'})
        (agent_dir / 'launches' / launch2).mkdir(parents=True, exist_ok=True)
        launch_files.write_request(agent_dir, launch2, {'expected_native_id': conv2})
        agy_bridge.write_ls_info(agent_dir, launch2, ls_addr, csrf_secret, conv2)
        cb_env2 = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch2}
        agy_bridge.handle_hook('PreInvocation', {'conversationId': conv2, 'invocationNum': 1}, env=cb_env2)
        self.assertEqual(len(requests), before_404 + 2)
        self.assertEqual(requests[-1]['body'], {'conversationId': conv2, 'annotations': {'title': 'delta'}})

        h_spec = read(self.root / 'harnesses' / 'agy' / 'harness.json')
        h_spec.setdefault('settings', {})['inbox_bridge'] = False
        write(self.root / 'harnesses' / 'agy' / 'harness.json', h_spec)
        write(agent_dir / 'runtime.json', {**rt_saved, 'state': 'stopped', 'pid': None})
        res_plain = agent_policy.rename(self.root, 'delta', 'epsilon')
        self.assertEqual(res_plain['session_name'], 'unavailable')

    def test_ask_question_hooks_report_waiting_and_clear_on_end_or_cancel(self):
        """An open Antigravity ask_question dialog leaves statusLine agent_state as working/tool_use, so PreToolUse
        and PostToolUse hooks must hold waiting across statusLine ticks and clear on answer, Esc, turn edges, or /clear
        without ever blocking the tool or reacting to subagents."""
        import io
        agent_id = str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        launch_id = str(uuid4())
        conv_id = str(uuid4())
        sub_conv = str(uuid4())
        next_conv = str(uuid4())
        launch_dir = agent_dir / 'launches' / launch_id
        launch_dir.mkdir(parents=True, exist_ok=True)
        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'qwait', 'harness': 'agy',
            'universe_id': read(self.root / 'universe.json')['id'],
            'workspace': str(self.work), 'phase': 'working',
            'native_session_id': conv_id,
        })
        launch_files.write_request(agent_dir, launch_id, {'expected_native_id': None})
        write(agent_dir / 'runtime.json', {
            'launch_id': launch_id,
            'state': 'running',
            'status': 'working',
            'native_mode': {'policy': 'auto', 'mode': 'bridge', 'bridge': BRIDGE},
            'native_bridge': BRIDGE,
            'control_endpoint': {'transport': 'unix-json', 'address': str(self.work / 'rpc.sock')},
        })
        cb_env = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch_id}
        pending_path = launch_dir / agy_bridge.QUESTION_PENDING_FILE

        # Subagent conversation, unrelated tools, and stale launch IDs return allow without mutating status.
        for bad_payload, exp_lid in (
            ({'conversationId': sub_conv, 'toolCall': {'id': 'q-sub', 'name': 'ask_question'}}, launch_id),
            ({'conversationId': conv_id, 'toolCall': {'id': 't-run', 'name': 'run_command'}}, launch_id),
            ({'conversationId': conv_id, 'toolCall': {'id': 'q-stale', 'name': 'ask_question'}}, str(uuid4())),
        ):
            self.assertEqual(
                agy_bridge.handle_hook('PreToolUse', bad_payload, env=cb_env, expected_launch_id=exp_lid),
                {'decision': 'allow'},
            )
            self.assertEqual(read(agent_dir / 'runtime.json').get('status'), 'working')
            self.assertFalse(pending_path.exists())

        # PreToolUse for ask_question returns allow, records pending marker, and sets waiting.
        self.assertEqual(
            agy_bridge.handle_hook(
                'PreToolUse',
                {'conversationId': conv_id, 'stepIdx': 4, 'toolCall': {'id': 'q-1', 'name': 'ask_question'}},
                env=cb_env, expected_launch_id=launch_id,
            ),
            {'decision': 'allow'},
        )
        self.assertEqual(read(agent_dir / 'runtime.json').get('status'), 'waiting')
        self.assertTrue(pending_path.exists())

        # Periodic statusLine ticks with agent_state=tool_use and tool_confirmation_pending=False keep waiting.
        agy_bridge.handle_statusline(
            {'conversation_id': conv_id, 'agent_state': 'tool_use', 'tool_confirmation_pending': False},
            env=cb_env,
        )
        self.assertEqual(read(agent_dir / 'runtime.json').get('status'), 'waiting')

        # Parallel ask_question calls stay waiting until all pending calls finish.
        self.assertEqual(
            agy_bridge.handle_hook(
                'PreToolUse',
                {'conversationId': conv_id, 'stepIdx': 5, 'toolCall': {'id': 'q-2', 'name': 'ask_question'}},
                env=cb_env, expected_launch_id=launch_id,
            ),
            {'decision': 'allow'},
        )
        self.assertEqual(
            agy_bridge.handle_hook(
                'PostToolUse',
                {'conversationId': conv_id, 'stepIdx': 4, 'toolCall': {'id': 'q-1', 'name': 'ask_question'}},
                env=cb_env, expected_launch_id=launch_id,
            ),
            {},
        )
        self.assertEqual(read(agent_dir / 'runtime.json').get('status'), 'waiting')
        self.assertEqual(
            agy_bridge.handle_hook(
                'PostToolUse',
                {'conversationId': conv_id, 'stepIdx': 5, 'toolCall': {'id': 'q-2', 'name': 'ask_question'}},
                env=cb_env, expected_launch_id=launch_id,
            ),
            {},
        )
        self.assertEqual(read(agent_dir / 'runtime.json').get('status'), 'working')
        self.assertFalse(pending_path.exists())

        # If a tool permission prompt is also pending in statusLine, PostToolUse clears the question but keeps waiting.
        agy_bridge.handle_hook(
            'PreToolUse',
            {'conversationId': conv_id, 'stepIdx': 6, 'toolCall': {'id': 'q-3', 'name': 'ask_question'}},
            env=cb_env, expected_launch_id=launch_id,
        )
        agy_bridge.handle_statusline(
            {'conversation_id': conv_id, 'agent_state': 'tool_use', 'tool_confirmation_pending': True},
            env=cb_env,
        )
        agy_bridge.handle_hook(
            'PostToolUse',
            {'conversationId': conv_id, 'stepIdx': 6, 'toolCall': {'id': 'q-3', 'name': 'ask_question'}},
            env=cb_env, expected_launch_id=launch_id,
        )
        self.assertFalse(pending_path.exists())
        self.assertEqual(read(agent_dir / 'runtime.json').get('status'), 'waiting')
        agy_bridge.handle_statusline(
            {'conversation_id': conv_id, 'agent_state': 'working', 'tool_confirmation_pending': False},
            env=cb_env,
        )
        self.assertEqual(read(agent_dir / 'runtime.json').get('status'), 'working')

        # Esc cancel / skipped PostToolUse: statusLine idle, PreInvocation, PostInvocation, Stop and /clear all clear it.
        for label, trigger, expected_status in (
            ('statusLine idle', lambda: agy_bridge.handle_statusline(
                {'conversation_id': conv_id, 'agent_state': 'idle'}, env=cb_env,
            ), 'idle'),
            ('PreInvocation', lambda: agy_bridge.handle_hook(
                'PreInvocation', {'conversationId': conv_id, 'invocationNum': 2}, env=cb_env,
            ), 'working'),
            ('PostInvocation', lambda: agy_bridge.handle_hook(
                'PostInvocation', {'conversationId': conv_id, 'initialNumSteps': 2}, env=cb_env,
            ), 'working'),
            ('Stop', lambda: agy_bridge.handle_hook(
                'Stop', {'conversationId': conv_id, 'terminationReason': 'USER_CANCELED'}, env=cb_env,
            ), 'waiting'),
        ):
            with self.subTest(clear=label):
                agy_bridge.handle_hook(
                    'PreToolUse',
                    {'conversationId': conv_id, 'stepIdx': 7, 'toolCall': {'id': f'q-{label}', 'name': 'ask_question'}},
                    env=cb_env, expected_launch_id=launch_id,
                )
                self.assertTrue(pending_path.exists())
                trigger()
                self.assertFalse(pending_path.exists())
                self.assertEqual(read(agent_dir / 'runtime.json').get('status'), expected_status)
                if label == 'Stop':
                    agy_bridge.handle_statusline(
                        {'conversation_id': conv_id, 'agent_state': 'working', 'tool_confirmation_pending': False},
                        env=cb_env,
                    )
                    self.assertEqual(read(agent_dir / 'runtime.json').get('status'), 'working')

        # Conversation switch (/clear) clears stale pending question marker from the departed conversation.
        agy_bridge.handle_hook(
            'PreToolUse',
            {'conversationId': conv_id, 'stepIdx': 8, 'toolCall': {'id': 'q-clear', 'name': 'ask_question'}},
            env=cb_env, expected_launch_id=launch_id,
        )
        self.assertTrue(pending_path.exists())
        agy_bridge.handle_statusline({'conversation_id': next_conv, 'agent_state': 'working'}, env=cb_env)
        self.assertFalse(pending_path.exists())
        self.assertEqual(read(agent_dir / 'runtime.json').get('status'), 'working')

        # CLI main() fail-open: an exception inside handle_hook still outputs {"decision": "allow"} for PreToolUse.
        buf = io.StringIO()
        with patch.object(agy_bridge, 'handle_hook', side_effect=RuntimeError('boom')), \
                patch('sys.stdin', io.StringIO('{}')), patch('sys.stdout', buf):
            self.assertEqual(agy_bridge.main(['hook', 'PreToolUse', '--launch-id', launch_id]), 0)
        self.assertEqual(json.loads(buf.getvalue()), {'decision': 'allow'})

    def test_subagent_hooks_statusline_and_shell_callbacks_are_ignored(self):
        """Subagent hooks, statusLine ticks and tool shells carry a root conversation ID different from their own
        conversation ID; without ignoring them, _observe_conversation mistakes subagents for /clear switches, moves
        the real root conversation into departed[], freezes status updates, and redirects queued messages to the subagent."""
        root_conv = str(uuid4())
        sub_1, sub_2, sub_3, next_root = (str(uuid4()) for _ in range(4))
        launch_id = str(uuid4())
        msg_id = str(uuid4())
        agent_id = str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        launch_dir = agent_dir / 'launches' / launch_id
        launch_dir.mkdir(parents=True, exist_ok=True)
        write(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'agy-sub-guard', 'harness': 'agy', 'workspace': str(self.work),
            'native_session_id': root_conv,
            'native_session_home': str(self.work / '.gemini' / 'antigravity-cli'),
        })
        write(agent_dir / 'runtime.json', {
            'launch_id': launch_id, 'state': 'running', 'status': 'working',
            'native_bridge': BRIDGE,
            'control_endpoint': {'transport': 'unix-json', 'address': str(launch_dir / 'rpc.sock')},
            'native_mode': {'policy': 'auto', 'mode': 'bridge', 'fallback_reason': None, 'bridge': BRIDGE},
        })
        write(launch_dir / 'request.json', {
            'agent_id': agent_id, 'harness': 'agy', 'workspace': str(self.work), 'expected_native_id': None,
        })
        agy_bridge.write_ls_info(agent_dir, launch_id, '127.0.0.1:43210', 'tok-root-' + 'a' * 16, conversation_id=root_conv)
        agy_bridge.write_receipt(
            agent_dir, msg_id, launch_id=launch_id, native_id=root_conv,
            route='hook-user-input', submitted_at=now(), text_sha256='hash', acknowledged=True,
        )
        agy_bridge.enqueue_message(agent_dir, launch_id, msg_id, root_conv, 'Root-only steer', mode='steer')

        base_env = {
            'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch_id,
            'HOME': str(self.work),
        }

        # 1. All 6 hook events from subagents (via payload rootConversationId, env ANTIGRAVITY_ROOT_CONVERSATION_ID,
        # malformed root ID, or payload/env disagreement) must be ignored without rebinding or stealing messages.
        subagent_cases = [
            ('payload-root', {'conversationId': sub_1, 'rootConversationId': root_conv}, base_env),
            ('env-root', {'conversationId': sub_2}, {**base_env, 'ANTIGRAVITY_ROOT_CONVERSATION_ID': root_conv}),
            ('malformed-root', {'conversationId': sub_1, 'rootConversationId': 'not-a-uuid'}, base_env),
            ('payload-env-mismatch', {'conversationId': root_conv, 'rootConversationId': root_conv}, {
                **base_env, 'ANTIGRAVITY_CONVERSATION_ID': sub_3, 'ANTIGRAVITY_ROOT_CONVERSATION_ID': root_conv,
            }),
        ]
        for label, extra_payload, env in subagent_cases:
            for event, payload_fields, expected_reply in (
                ('SessionStart', {}, {}),
                ('PreInvocation', {'invocationNum': 0, 'initialNumSteps': 2}, {}),
                ('PostInvocation', {'invocationNum': 0, 'initialNumSteps': 2}, {}),
                ('Stop', {'terminationReason': 'DONE'}, {}),
                ('PreToolUse', {'stepIdx': 5, 'toolCall': {'id': f'q-{label}', 'name': 'ask_question'}}, {'decision': 'allow'}),
                ('PostToolUse', {'stepIdx': 5, 'toolCall': {'id': f'q-{label}', 'name': 'ask_question'}}, {}),
            ):
                with self.subTest(case=label, event=event):
                    reply = agy_bridge.handle_hook(
                        event, {**payload_fields, **extra_payload}, env=env, expected_launch_id=launch_id,
                    )
                    self.assertEqual(reply, expected_reply)
                    if event == 'PreToolUse':
                        self.assertFalse((launch_dir / agy_bridge.QUESTION_PENDING_FILE).exists())

        self.assertEqual(read(agent_dir / 'properties.json')['native_session_id'], root_conv)
        self.assertFalse((agent_dir / 'sessions.jsonl').exists())
        self.assertEqual(agy_bridge.read_ls_info(agent_dir, launch_id)['conversation_id'], root_conv)
        self.assertEqual(read(agent_dir / 'runtime.json')['status'], 'working')
        self.assertFalse((launch_dir / agy_bridge.QUESTION_PENDING_FILE).exists())
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, msg_id), 'queued')
        # Unbound agent with missing conversationId and a root marker must still be treated as subagent (None != None).
        self.assertTrue(agy_bridge.is_subagent_callback(None, {'rootConversationId': root_conv}, base_env, bound_conv=None))

        # 2. Subagent statusLine ticks must not switch sessions or change runtime.json status.
        for sl_payload, sl_env in (
            ({'conversation_id': sub_1, 'root_conversation_id': root_conv, 'agent_state': 'idle'}, base_env),
            ({'conversation_id': sub_1, 'rootConversationId': root_conv, 'agent_state': 'idle'}, base_env),
            ({'conversation_id': sub_2, 'agent_state': 'idle'}, {**base_env, 'ANTIGRAVITY_ROOT_CONVERSATION_ID': root_conv}),
        ):
            line = agy_bridge.handle_statusline(sl_payload, env=sl_env)
            self.assertIn('mv2:agy-sub-guard', line)
        self.assertEqual(read(agent_dir / 'properties.json')['native_session_id'], root_conv)
        self.assertEqual(read(agent_dir / 'runtime.json')['status'], 'working')
        self.assertFalse((agent_dir / 'sessions.jsonl').exists())

        # 3. Subagent shell_callback / prepare_shell_callback must return None (both bound and unbound).
        adapter = AgyAdapter.configured('agy', {})
        unbound_session = SessionHandle(
            agent_id, 'agy', str(self.work), native_id=None, session_file=str(agent_dir / 'session.jsonl'),
            launch_id=launch_id, bridge=None,
            native_mode={'policy': 'auto', 'mode': 'bridge', 'fallback_reason': None, 'bridge': BRIDGE},
        )
        ls_env_base = {
            'ANTIGRAVITY_LS_ADDRESS': '127.0.0.1:43211',
            'ANTIGRAVITY_CSRF_TOKEN': 'tok-sub-' + 'b' * 16,
        }
        for sub_env in (
            {**ls_env_base, 'ANTIGRAVITY_CONVERSATION_ID': sub_1, 'ANTIGRAVITY_ROOT_CONVERSATION_ID': root_conv},
            {**ls_env_base, 'ANTIGRAVITY_ROOT_CONVERSATION_ID': root_conv},
            {**ls_env_base, 'ANTIGRAVITY_CONVERSATION_ID': sub_1, 'ANTIGRAVITY_ROOT_CONVERSATION_ID': 'bad-root'},
        ):
            self.assertIsNone(adapter.shell_callback(unbound_session, sub_env))
            self.assertIsNone(agy_bridge.prepare_shell_callback(agent_dir, launch_id, None, None, sub_env))
        # Root shell callback with matching ANTIGRAVITY_ROOT_CONVERSATION_ID == ANTIGRAVITY_CONVERSATION_ID succeeds.
        root_env = {**ls_env_base, 'ANTIGRAVITY_CONVERSATION_ID': root_conv, 'ANTIGRAVITY_ROOT_CONVERSATION_ID': root_conv}
        ok_cb = adapter.shell_callback(unbound_session, root_env)
        self.assertIsNotNone(ok_cb)
        self.assertEqual(ok_cb.native_id, root_conv)

        # 4. Root PreInvocation with matching rootConversationId still delivers the queued follow-up after idle wake
        # (and promptless statusLine with matching env root, plus real /clear with rootConversationId == next_root, still work).
        root_hook_env = {**base_env, 'ANTIGRAVITY_CONVERSATION_ID': root_conv, 'ANTIGRAVITY_ROOT_CONVERSATION_ID': root_conv}
        agy_bridge.handle_statusline({'agent_state': 'idle'}, env=root_hook_env)
        self.assertEqual(read(agent_dir / 'runtime.json')['status'], 'idle')
        agy_bridge.handle_statusline(
            {'conversation_id': root_conv, 'root_conversation_id': root_conv, 'agent_state': 'working'},
            env=root_hook_env,
        )
        self.assertEqual(read(agent_dir / 'runtime.json')['status'], 'working')
        agy_bridge.handle_statusline(
            {'conversation_id': root_conv, 'root_conversation_id': root_conv, 'agent_state': 'idle'},
            env=root_hook_env,
        )
        self.assertEqual(read(agent_dir / 'runtime.json')['status'], 'idle')
        # A matching root steer delivered on PreInvocation succeeds while subagent hooks never touched the queue.
        reply = agy_bridge.handle_hook(
            'PreInvocation',
            {'conversationId': root_conv, 'rootConversationId': root_conv, 'invocationNum': 0, 'initialNumSteps': 2},
            env=root_hook_env, expected_launch_id=launch_id,
        )
        self.assertEqual(reply, {'injectSteps': [{'userMessage': 'Root-only steer'}]})
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, msg_id), 'handed_off')
        # Genuine /clear on the root conversation (rootConversationId == next_root) still rebinds normally.
        agy_bridge.handle_hook(
            'SessionStart',
            {'conversationId': next_root, 'rootConversationId': next_root},
            env={**base_env, 'ANTIGRAVITY_CONVERSATION_ID': next_root, 'ANTIGRAVITY_ROOT_CONVERSATION_ID': next_root},
            expected_launch_id=launch_id,
        )
        self.assertEqual(read(agent_dir / 'properties.json')['native_session_id'], next_root)
        self.assertTrue((agent_dir / 'sessions.jsonl').exists())

    def test_bound_subagent_conversation_still_receives_hooks_statusline_and_shell_callbacks(self):
        """An agent already bound to a subagent conversation (stranded before upgrade and resumed) still carries the old
        root ID on its own callbacks; filtering it out would silently drop steers, loop idle wake pings, and freeze
        statusLine and shell_callback."""
        old_root, child_conv, grandchild_conv, next_root = (str(uuid4()) for _ in range(4))
        agent_id, launch_id = str(uuid4()), str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        launch_dir = agent_dir / 'launches' / launch_id
        launch_dir.mkdir(parents=True, exist_ok=True)
        props = {
            'id': agent_id, 'name': 'agy-stranded', 'harness': 'agy', 'workspace': str(self.work),
            'native_session_provider': 'agy', 'native_session_id': child_conv,
            'native_session_home': str(self.work / '.gemini' / 'antigravity-cli'),
        }
        write(agent_dir / 'properties.json', props)
        write(agent_dir / 'runtime.json', {
            'launch_id': launch_id, 'state': 'running', 'status': 'working',
            'native_bridge': BRIDGE,
            'control_endpoint': {'transport': 'unix-json', 'address': str(launch_dir / 'rpc.sock')},
            'native_mode': {'policy': 'auto', 'mode': 'bridge', 'fallback_reason': None, 'bridge': BRIDGE},
        })
        write(launch_dir / 'request.json', {
            'agent_id': agent_id, 'harness': 'agy', 'workspace': str(self.work), 'expected_native_id': child_conv,
        })
        agy_bridge.write_ls_info(
            agent_dir, launch_id, '127.0.0.1:43210', 'tok-child-' + 'a' * 16, conversation_id=child_conv,
        )
        base_env = {
            'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch_id,
            'HOME': str(self.work),
        }
        child_env = {
            **base_env, 'ANTIGRAVITY_CONVERSATION_ID': child_conv, 'ANTIGRAVITY_ROOT_CONVERSATION_ID': old_root,
        }

        # 1. Hooks on the bound child conversation observe the resumed session and inject a queued steer.
        agy_bridge.handle_hook(
            'SessionStart', {'conversationId': child_conv, 'rootConversationId': old_root},
            env=base_env, expected_launch_id=launch_id,
        )
        self.assertTrue(agy_bridge._read_session_state(agent_dir, launch_id)['observed_expected'])
        steer_id = str(uuid4())
        agy_bridge.write_receipt(
            agent_dir, steer_id, launch_id=launch_id, native_id=child_conv,
            route='hook-user-input', submitted_at=now(), text_sha256='hash-steer', acknowledged=True,
        )
        agy_bridge.enqueue_message(agent_dir, launch_id, steer_id, child_conv, 'Bound child steer', mode='steer')
        # Nested subagent, malformed root and payload/env disagreement must NOT steal the steer or rebind.
        for bad_label, bad_payload, bad_env in (
            ('grandchild-old-root', {'conversationId': grandchild_conv, 'rootConversationId': old_root}, base_env),
            ('grandchild-child-root', {'conversationId': grandchild_conv, 'rootConversationId': child_conv}, base_env),
            ('malformed-on-bound', {'conversationId': child_conv, 'rootConversationId': 'not-a-uuid'}, base_env),
            ('env-mismatch-on-bound', {'conversationId': child_conv, 'rootConversationId': old_root}, {
                **base_env, 'ANTIGRAVITY_CONVERSATION_ID': grandchild_conv, 'ANTIGRAVITY_ROOT_CONVERSATION_ID': old_root,
            }),
        ):
            with self.subTest(rejected=bad_label):
                self.assertEqual(
                    agy_bridge.handle_hook(
                        'PreInvocation', {'invocationNum': 0, 'initialNumSteps': 2, **bad_payload},
                        env=bad_env, expected_launch_id=launch_id,
                    ),
                    {},
                )
        self.assertEqual(read(agent_dir / 'properties.json')['native_session_id'], child_conv)
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, steer_id), 'queued')

        steer_reply = agy_bridge.handle_hook(
            'PreInvocation',
            {'conversationId': child_conv, 'rootConversationId': old_root, 'invocationNum': 0, 'initialNumSteps': 2},
            env=base_env, expected_launch_id=launch_id,
        )
        self.assertEqual(steer_reply, {'injectSteps': [{'userMessage': 'Bound child steer'}]})
        self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, steer_id), 'handed_off')

        # 2. Idle follow-up: one wake ping, injected once at PreInvocation, and 3 later idle ticks send no more pings.
        agy_bridge.handle_hook(
            'Stop', {'conversationId': child_conv, 'rootConversationId': old_root, 'terminationReason': 'DONE'},
            env=base_env, expected_launch_id=launch_id,
        )
        write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'status': 'idle'})
        idle_id = str(uuid4())
        agy_bridge.write_receipt(
            agent_dir, idle_id, launch_id=launch_id, native_id=child_conv,
            route='hook-user-input', submitted_at=now(), text_sha256='hash-idle', acknowledged=True,
        )
        agy_bridge.enqueue_message(agent_dir, launch_id, idle_id, child_conv, 'Bound child idle msg', mode='follow-up')
        pings = []
        with patch.object(agy_bridge, 'pin_loopback_endpoint', return_value='127.0.0.1:43210'), \
             patch.object(
                 agy_bridge.subprocess, 'run',
                 side_effect=lambda argv, **kw: (pings.append(argv), subprocess.CompletedProcess(argv, 0, 'ok', ''))[1],
             ), \
             patch.object(agy_bridge, 'IDLE_FLUSH_GRACE_SECONDS', 0), \
             patch.object(agy_bridge, 'SUBMITTING_TIMEOUT_SECONDS', 0):
            self.assertTrue(agy_bridge._flush_idle_followup(agent_dir, launch_id, props, child_conv, agy_executable='agy'))
            self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, idle_id), 'wake_pending')
            wake_reply = agy_bridge.handle_hook(
                'PreInvocation',
                {'conversationId': child_conv, 'rootConversationId': old_root, 'invocationNum': 0, 'initialNumSteps': 3},
                env=base_env, expected_launch_id=launch_id,
            )
            self.assertEqual(wake_reply, {'injectSteps': [{'userMessage': 'Bound child idle msg'}]})
            self.assertEqual(agy_bridge.followup_state(agent_dir, launch_id, idle_id), 'handed_off')
            # End the woken turn and run three more idle periods: no repeated pings.
            write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'status': 'idle'})
            for _ in range(3):
                self.assertFalse(agy_bridge._flush_idle_followup(agent_dir, launch_id, props, child_conv, agy_executable='agy'))
        self.assertEqual(len(pings), 1)

        # 3. statusLine on the bound child conversation updates status while grandchild and malformed ticks are ignored.
        write(agent_dir / 'runtime.json', {**read(agent_dir / 'runtime.json'), 'status': 'working'})
        agy_bridge.handle_statusline(
            {'conversation_id': grandchild_conv, 'rootConversationId': old_root, 'agent_state': 'idle'}, env=base_env,
        )
        agy_bridge.handle_statusline(
            {'conversation_id': child_conv, 'rootConversationId': 'not-a-uuid', 'agent_state': 'idle'}, env=base_env,
        )
        self.assertEqual(read(agent_dir / 'runtime.json')['status'], 'working')
        agy_bridge.handle_statusline(
            {'conversation_id': child_conv, 'rootConversationId': old_root, 'agent_state': 'idle'}, env=base_env,
        )
        self.assertEqual(read(agent_dir / 'runtime.json')['status'], 'idle')
        agy_bridge.handle_statusline({'agent_state': 'working'}, env=child_env)
        self.assertEqual(read(agent_dir / 'runtime.json')['status'], 'working')

        # 4. shell_callback / prepare_shell_callback accept the bound child conversation and still reject grandchildren.
        adapter = AgyAdapter.configured('agy', {})
        bound_session = SessionHandle(
            agent_id, 'agy', str(self.work), native_id=child_conv, session_file=str(agent_dir / 'session.jsonl'),
            launch_id=launch_id, bridge=BRIDGE,
            native_mode={'policy': 'auto', 'mode': 'bridge', 'fallback_reason': None, 'bridge': BRIDGE},
        )
        ls_new = {'ANTIGRAVITY_LS_ADDRESS': '127.0.0.1:43219', 'ANTIGRAVITY_CSRF_TOKEN': 'tok-refresh-' + 'c' * 16}
        grandchild_shell_env = {
            **ls_new, 'ANTIGRAVITY_CONVERSATION_ID': grandchild_conv, 'ANTIGRAVITY_ROOT_CONVERSATION_ID': old_root,
        }
        self.assertIsNone(agy_bridge.prepare_shell_callback(agent_dir, launch_id, child_conv, BRIDGE, grandchild_shell_env))
        self.assertIsNone(adapter.shell_callback(bound_session, grandchild_shell_env))
        self.assertIsNone(agy_bridge.prepare_shell_callback(
            agent_dir, launch_id, child_conv, BRIDGE,
            {**ls_new, 'ANTIGRAVITY_CONVERSATION_ID': child_conv, 'ANTIGRAVITY_ROOT_CONVERSATION_ID': 'bad-root'},
        ))
        child_shell_env = {
            **ls_new, 'ANTIGRAVITY_CONVERSATION_ID': child_conv, 'ANTIGRAVITY_ROOT_CONVERSATION_ID': old_root,
        }
        cb = adapter.shell_callback(bound_session, child_shell_env)
        self.assertIsNotNone(cb)
        self.assertEqual(cb.native_id, child_conv)
        self.assertIn(agy_bridge.LS_FILE, cb.launch_files)

        # 5. Genuine /clear on the bound child conversation still rebinds cleanly to the new root.
        agy_bridge.handle_hook(
            'SessionStart', {'conversationId': next_root, 'rootConversationId': next_root},
            env={**base_env, 'ANTIGRAVITY_CONVERSATION_ID': next_root, 'ANTIGRAVITY_ROOT_CONVERSATION_ID': next_root},
            expected_launch_id=launch_id,
        )
        self.assertEqual(read(agent_dir / 'properties.json')['native_session_id'], next_root)
        self.assertTrue((agent_dir / 'sessions.jsonl').exists())


class AgyPluginLaunchTest(BaseTest):
    """Plugin --add-dir rejection, reserved unset_env, peer conflicts, lost connection and final-env checks."""

    def test_plugin_step2_path_rejection_reserved_unsets_and_peer_disagreement(self):
        """Unsuitable plugin --add-dir paths, explicit unset_env conflicts, and disagreeing peers must each refuse the
        launch (BrokenPlugins, never starting tmux, naming every offending plugin regardless of order); default
        NO_COLOR must not block plugins, and accepted plugin GEMINI_API_KEY must reach account_models."""
        from multiverse.plugins import harness as plugin_harness, testing as plugin_testing

        # Use PluginTestCase's harness setup inside a clean temporary universe.
        class _Env(plugin_testing.PluginTestCase):
            bundled = False
            def runTest(self):
                pass

        pt = _Env()
        pt.setUp()
        self.addCleanup(pt.tearDown)

        home = pt.home
        agy_dir = home / '.gemini' / 'antigravity-cli'
        agy_dir.mkdir(parents=True, exist_ok=True)
        (agy_dir / 'settings.json').write_text(json.dumps({'trustedWorkspaces': [os.path.realpath(pt.root.parent)]}))
        fake_agy = pt.work / 'fake-agy'
        fake_agy.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then echo "1.5.22"; exit 0; fi\nexit 0\n')
        fake_agy.chmod(0o755)

        good_plug = pt.write_plugin('good-dir-plug', {
            'module': 'plugin', 'extends': ['bootstrap'], 'permissions': ['harness.agy'],
            'harnesses': {'agy': [{'dir': 'agy'}]},
        }, {'plugin.py': 'def register(mv): mv.bootstrap.line("GOOD_BOOTSTRAP_MARKER")\n'})
        good_dir = good_plug / 'agy'
        good_dir.mkdir()
        pt.enable('good-dir-plug')

        ssh_dir = home / '.ssh'
        ssh_dir.mkdir(parents=True, exist_ok=True)
        bad_plug = pt.write_plugin('bad-dir-plug', {
            'module': 'plugin', 'extends': ['bootstrap'], 'permissions': ['harness.agy'],
            'harnesses': {'agy': [{'dir': 'agy'}]},
        }, {'plugin.py': 'def register(mv): mv.bootstrap.line("BAD_DIR_BOOTSTRAP_MARKER")\n'})
        (bad_plug / 'agy').symlink_to(ssh_dir)
        pt.enable('bad-dir-plug')

        broad_plug = pt.write_plugin('broad-dir-plug', {
            'module': 'plugin', 'extends': ['bootstrap'], 'permissions': ['harness.agy'],
            'harnesses': {'agy': [{'dir': 'agy'}]},
        }, {'plugin.py': 'def register(mv): mv.bootstrap.line("BROAD_DIR_BOOTSTRAP_MARKER")\n'})
        (broad_plug / 'agy').symlink_to(Path('/usr'))
        pt.enable('broad-dir-plug')

        pt.write_plugin('nocolor-plug', {
            'module': 'plugin', 'extends': ['launch', 'bootstrap'], 'permissions': ['harness.agy'],
        }, {'plugin.py': (
            'from multiverse.plugins import api\n'
            'def register(mv):\n'
            '    mv.bootstrap.line("NOCOLOR_BOOTSTRAP_MARKER")\n'
            '    @mv.launch.contribute("agy")\n'
            '    def agy_c(info):\n'
            '        return api.Contribution(environment={"NO_COLOR": "1", "GEMINI_API_KEY": "plugin-key"})\n'
        )})
        pt.enable('nocolor-plug')

        harness_path = pt.root / 'harnesses' / 'agy' / 'harness.json'
        backend = Mock()
        backend.create.return_value = {'socket': str(pt.work / 'p.sock'), 'session': '$1', 'pane': '%1'}
        seen_api_keys = []

        def fake_account_models(exe, environment, *, path=None, unset_env=()):
            seen_api_keys.append(environment.get('GEMINI_API_KEY'))
            if environment.get('GEMINI_API_KEY') == 'plugin-key':
                return ('gemini-4-argon', 'gemini-4-neon-high')
            return ('gemini-4-neon-high',)

        with patch.object(lifecycle, 'Tmux', return_value=backend), \
                patch.object(lifecycle, 'observe', return_value={'live': 'dormant'}), \
                patch('multiverse.terminal.recovery.observe', return_value=('', None)), \
                patch.object(agy, 'account_models', side_effect=fake_account_models):
            # 1. Bad/broad --add-dir plugins refuse the launch together without starting tmux.
            write(harness_path, {'schema': 2, 'adapter': 'agy', 'settings': {'executable': str(fake_agy)}})
            with self.assertRaises(ValueError) as bad_err:
                lifecycle.start(
                    pt.root, name='plug-bad', task='hi', harness='agy', model='gemini-4-argon',
                    socket_path=str(pt.work / 'p.sock'),
                )
            bad_msg = str(bad_err.exception)
            self.assertIn('bad-dir-plug', bad_msg)
            self.assertIn('broad-dir-plug', bad_msg)
            self.assertNotIn('good-dir-plug', bad_msg)
            self.assertNotIn('nocolor-plug', bad_msg)
            self.assertIn('protected credential or home root', bad_msg)
            self.assertIn('too broad a filesystem root', bad_msg)
            self.assertIn('plugins disable bad-dir-plug', bad_msg)
            self.assertIn('plugins disable broad-dir-plug', bad_msg)
            self.assertIn('Saved input:', bad_msg)
            backend.create.assert_not_called()

            # Direct adapter spawn raises BrokenPlugins with structured .broken and .clashes.
            direct_agent_dir = pt.root / 'state' / 'agents' / 'direct-bad-agent'
            direct_launch_dir = direct_agent_dir / 'launches' / 'l-bad'
            direct_launch_dir.mkdir(parents=True, exist_ok=True)
            direct_values = {
                'name': 'plug-bad', 'agent_id': direct_agent_dir.name, 'session_id': '', 'bootstrap': 'b',
                'bootstrap_json': '"b"', 'task': 'hi', 'agent_dir': str(direct_agent_dir),
                'launch_dir': str(direct_launch_dir),
                'harness_dir': str(pt.root / 'harnesses' / 'agy'),
                'session_file': '', 'bootstrap_file': str(direct_launch_dir / 'AGENTS.md'),
                'task_file': '', 'workspace': str(pt.work), 'model': 'gemini-4-argon',
                'control_socket': str(pt.work / 'p.sock'),
            }
            with self.assertRaises(plugin_harness.BrokenPlugins) as direct_err:
                harnesses.load(pt.root, 'agy').spawn(LaunchContext('spawn', direct_values))
            self.assertEqual(set(direct_err.exception.broken), {'bad-dir-plug', 'broad-dir-plug'})
            self.assertEqual(direct_err.exception.clashes, [])

            # 2. Once those broken plugins are disabled, good-dir-plug and nocolor-plug launch cleanly;
            #    default NO_COLOR does NOT block nocolor-plug, and plugin GEMINI_API_KEY reaches account_models.
            pt.enable('bad-dir-plug', on=False)
            pt.enable('broad-dir-plug', on=False)
            started = lifecycle.start(
                pt.root, name='plug-ok', task='hi', harness='agy', model='gemini-4-argon',
                socket_path=str(pt.work / 'p.sock'),
            )
            agent_dir = agents.directory(pt.root, started['id'])
            launch_dir = agent_dir / 'launches' / started['runtime']['launch_id']
            req = read(launch_dir / 'request.json')
            agents_md = (launch_dir / 'AGENTS.md').read_text()
            plug_rec = started['runtime']['plugins']['plugins']

            self.assertEqual(plug_rec['good-dir-plug']['state'], 'loaded')
            self.assertIn('agy_add_dirs', plug_rec['good-dir-plug']['added'])
            self.assertIn(str(good_dir.resolve()), req['argv'])
            self.assertIn('GOOD_BOOTSTRAP_MARKER', agents_md)
            self.assertNotIn(str(ssh_dir.resolve()), req['argv'])
            self.assertNotIn(str(Path('/usr').resolve()), req['argv'])

            self.assertEqual(plug_rec['nocolor-plug']['state'], 'loaded')
            self.assertIn('NOCOLOR_BOOTSTRAP_MARKER', agents_md)
            self.assertEqual(req['env'].get('NO_COLOR'), '1')
            self.assertEqual(seen_api_keys[-1], 'plugin-key')

            # 3. Explicit settings.unset_env=["NO_COLOR"] refuses the launch naming nocolor-plug.
            backend.create.reset_mock()
            write(harness_path, {'schema': 2, 'adapter': 'agy', 'settings': {
                'executable': str(fake_agy), 'unset_env': ['NO_COLOR'],
            }})
            with self.assertRaises(ValueError) as reserved_err:
                lifecycle.start(
                    pt.root, name='plug-reserved', task='hi', harness='agy', model='gemini-4-neon',
                    socket_path=str(pt.work / 'p.sock'),
                )
            self.assertIn('Plugin nocolor-plug', str(reserved_err.exception))
            self.assertIn('removes NO_COLOR', str(reserved_err.exception))
            backend.create.assert_not_called()

            # 4. Order-independent pairwise disagreement refuses the launch naming both plugins regardless of order.
            write(harness_path, {'schema': 2, 'adapter': 'agy', 'settings': {'executable': str(fake_agy)}})
            for first_name, second_name in (('aaa-clash', 'zzz-clash'), ('zzz-clash-2', 'aaa-clash-2')):
                with self.subTest(pair=(first_name, second_name)):
                    backend.create.reset_mock()
                    pt.write_plugin(first_name, {
                        'module': 'plugin', 'extends': ['launch', 'bootstrap'], 'permissions': ['harness.agy'],
                    }, {'plugin.py': (
                        'from multiverse.plugins import api\n'
                        'def register(mv):\n'
                        f'    mv.bootstrap.line("BOOT_{first_name}")\n'
                        '    @mv.launch.contribute("agy")\n'
                        '    def c(info): return api.Contribution(environment={"SHARED_CONFLICT": "one"})\n'
                    )})
                    pt.write_plugin(second_name, {
                        'module': 'plugin', 'extends': ['launch', 'bootstrap'], 'permissions': ['harness.agy'],
                    }, {'plugin.py': (
                        'from multiverse.plugins import api\n'
                        'def register(mv):\n'
                        f'    mv.bootstrap.line("BOOT_{second_name}")\n'
                        '    @mv.launch.contribute("agy")\n'
                        '    def c(info): return api.Contribution(environment={"SHARED_CONFLICT": "two"})\n'
                    )})
                    pt.enable(first_name)
                    pt.enable(second_name)
                    with self.assertRaises(ValueError) as clash_err:
                        lifecycle.start(
                            pt.root, name=f'clash-{first_name}', task='hi', harness='agy', model='gemini-4-neon',
                            socket_path=str(pt.work / 'p.sock'),
                        )
                    ordered = tuple(sorted((first_name, second_name)))
                    self.assertIn(f'Plugins {ordered[0]} and {ordered[1]}', str(clash_err.exception))
                    self.assertIn('SHARED_CONFLICT', str(clash_err.exception))
                    backend.create.assert_not_called()
                    pt.enable(first_name, on=False)
                    pt.enable(second_name, on=False)

    def test_plugin_lost_connection_refuses_auto_fallback_but_allows_explicit_plain(self):
        """When auto inbox_bridge falls back to plain (older agy or damaged personal settings), a person-enabled
        needs_bridge plugin must refuse the launch naming the fallback reason; explicit inbox_bridge false must start
        plain noting the skipped plugin in the launch's problems, and an unreadable agy version must refuse a
        version-bounded plugin."""
        from multiverse.plugins import harness as plugin_harness, testing as plugin_testing

        class _Env(plugin_testing.PluginTestCase):
            bundled = False
            def runTest(self):
                pass

        pt = _Env()
        pt.setUp()
        self.addCleanup(pt.tearDown)

        home = pt.home
        agy_dir = home / '.gemini' / 'antigravity-cli'
        agy_dir.mkdir(parents=True, exist_ok=True)
        trusted_json = json.dumps({'trustedWorkspaces': [os.path.realpath(pt.root.parent)]})
        (agy_dir / 'settings.json').write_text(trusted_json)

        good_agy = pt.work / 'good-agy'
        good_agy.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then echo "1.5.22"; exit 0; fi\nexit 0\n')
        good_agy.chmod(0o755)
        old_agy = pt.work / 'old-agy'
        old_agy.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then echo "1.5.15"; exit 0; fi\nexit 0\n')
        old_agy.chmod(0o755)
        unreadable_agy = pt.work / 'unreadable-agy'
        unreadable_agy.write_text('#!/bin/sh\nexit 1\n')
        unreadable_agy.chmod(0o755)

        bridge_plug = pt.write_plugin('bridge-only-plug', {
            'permissions': ['harness.agy'],
            'harnesses': {'agy': [{'dir': 'agy', 'needs_bridge': True}]},
        })
        (bridge_plug / 'agy').mkdir()
        pt.enable('bridge-only-plug')

        plain_plug = pt.write_plugin('plain-plug', {
            'permissions': ['harness.agy'],
            'harnesses': {'agy': [{'dir': 'agy'}]},
        })
        (plain_plug / 'agy').mkdir()
        pt.enable('plain-plug')

        harness_path = pt.root / 'harnesses' / 'agy' / 'harness.json'
        backend = Mock()
        backend.create.return_value = {'socket': str(pt.work / 'p.sock'), 'session': '$1', 'pane': '%1'}

        with patch.object(lifecycle, 'Tmux', return_value=backend), \
                patch.object(lifecycle, 'observe', return_value={'live': 'dormant'}), \
                patch('multiverse.terminal.recovery.observe', return_value=('', None)), \
                patch.object(agy, 'account_models', return_value=('gemini-4-neon-high',)):
            # 1. Auto fallback because agy is older than MIN_BRIDGE_VERSION refuses for bridge-only-plug.
            write(harness_path, {'schema': 2, 'adapter': 'agy', 'settings': {'executable': str(old_agy)}})
            with self.assertRaises(ValueError) as old_err:
                lifecycle.start(
                    pt.root, name='lost-old', task='hi', harness='agy', model='gemini-4-neon',
                    socket_path=str(pt.work / 'p.sock'),
                )
            old_msg = str(old_err.exception)
            self.assertIn('Plugin bridge-only-plug', old_msg)
            self.assertNotIn('plain-plug', old_msg)
            self.assertIn('live connection', old_msg)
            self.assertIn('1.5.15', old_msg)
            self.assertIn('Saved input:', old_msg)
            backend.create.assert_not_called()

            # 2. Auto fallback because personal settings.json is damaged refuses for bridge-only-plug.
            write(harness_path, {'schema': 2, 'adapter': 'agy', 'settings': {'executable': str(good_agy)}})
            (agy_dir / 'settings.json').write_text('{')
            with self.assertRaises(ValueError) as bad_cfg_err:
                lifecycle.start(
                    pt.root, name='lost-cfg', harness='agy', model='gemini-4-neon',
                    socket_path=str(pt.work / 'p.sock'),
                )
            cfg_msg = str(bad_cfg_err.exception)
            self.assertIn('Plugin bridge-only-plug', cfg_msg)
            self.assertIn('live connection', cfg_msg)
            self.assertIn('settings.json', cfg_msg)
            backend.create.assert_not_called()
            (agy_dir / 'settings.json').write_text(trusted_json)

            # 3. Explicit inbox_bridge: false starts plain and notes bridge-only-plug in the launch's problems.
            write(harness_path, {'schema': 2, 'adapter': 'agy', 'settings': {
                'executable': str(old_agy), 'inbox_bridge': False,
            }})
            explicit_plain = lifecycle.start(
                pt.root, name='explicit-plain', task='hi', harness='agy', model='gemini-4-neon',
                socket_path=str(pt.work / 'p.sock'),
            )
            self.assertEqual(explicit_plain['runtime']['native_mode']['mode'], 'plain')
            plug_rec = explicit_plain['runtime']['plugins']['plugins']
            self.assertEqual(plug_rec['bridge-only-plug']['state'], 'skipped')
            self.assertTrue(any('bridge-only-plug' in p and 'bridge' in p
                                for p in explicit_plain['runtime']['plugins'].get('problems', ())))
            self.assertEqual(plug_rec['plain-plug']['state'], 'loaded')

            # 4. Auto fallback still succeeds once bridge-only-plug is disabled.
            pt.enable('bridge-only-plug', on=False)
            write(harness_path, {'schema': 2, 'adapter': 'agy', 'settings': {'executable': str(old_agy)}})
            auto_plain = lifecycle.start(
                pt.root, name='auto-plain', task='hi', harness='agy', model='gemini-4-neon',
                socket_path=str(pt.work / 'p.sock'),
            )
            self.assertEqual(auto_plain['runtime']['native_mode']['mode'], 'plain')
            self.assertIn('1.5.15', auto_plain['runtime']['native_mode']['fallback_reason'])
            self.assertEqual(auto_plain['runtime']['plugins']['plugins']['plain-plug']['state'], 'loaded')

            # 5. Unreadable agy version refuses when an enabled plugin declares version bounds.
            backend.create.reset_mock()
            bounded_plug = pt.write_plugin('bounded-plug', {
                'permissions': ['harness.agy'],
                'harnesses': {'agy': [{'dir': 'agy', 'min_version': '1.5.20'}]},
            })
            (bounded_plug / 'agy').mkdir()
            pt.enable('bounded-plug')
            write(harness_path, {'schema': 2, 'adapter': 'agy', 'settings': {'executable': str(unreadable_agy)}})
            with self.assertRaises(ValueError) as ver_err:
                lifecycle.start(
                    pt.root, name='ver-unknown', task='hi', harness='agy', model='gemini-4-neon',
                    socket_path=str(pt.work / 'p.sock'),
                )
            self.assertIn('could not read the version', str(ver_err.exception))
            self.assertIn('bounded-plug', str(ver_err.exception))
            backend.create.assert_not_called()


class AgyTmuxLaunchTest(TerminalBase):
    def setUp(self):
        super().setUp()
        bad_python = forbidden_python(self.work)
        self.enterContext(patch.dict(os.environ, {
            'HOME': str(self.work),
            'PATH': str(bad_python) + os.pathsep + os.environ['PATH'],
        }))
        self.enterContext(patch.object(lifecycle, '_cli_path', return_value=mv2_launcher(self.work)))

    def _trust_workspace(self, workspace=None):
        settings = self.work / '.gemini' / 'antigravity-cli' / 'settings.json'
        settings.parent.mkdir(parents=True, exist_ok=True)
        existing = json.loads(settings.read_text()) if settings.exists() else {}
        trusted = list(existing.get('trustedWorkspaces') or [])
        target = os.path.realpath(workspace or self.work)
        if target not in trusted:
            trusted.append(target)
        existing['trustedWorkspaces'] = trusted
        settings.write_text(json.dumps(existing) + '\n')
        return settings

    def test_tmux_bridge_shell_handoff_drains_startup_queue_and_cleans_ls_file(self):
        """A real tmux launch with a fake agy binary scrubs PARENT_AGY, writes 0600 launch_files, activates the bridge
        via mv2 report, wakes the idle session for a held startup message with an agentapi ping, and unlinks
        agy-ls.json on exit; fragile because runner StartupDelivery, shell callback handoff and exit cleanup span
        three separate processes."""
        self._trust_workspace()
        server = _LoopbackListener()
        self.addCleanup(server.close)
        conv_id = str(uuid4())
        delivered_log = self.work / 'delivered.json'
        seen_log = self.work / 'seen.json'
        fake_agy = self.root / 'harnesses' / 'agy' / 'fake-agy'
        fake_agy.write_text(
            f"#!{sys.executable}\n"
            "import json, os, subprocess, sys, time\nfrom pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "if args == ['--version']:\n"
            "    print('agy 1.5.17', flush=True)\n"
            "    sys.exit(0)\n"
            "if args[:2] == ['agentapi', 'send-message']:\n"
            f"    Path({str(delivered_log)!r}).write_text(json.dumps({{'conv': args[2], 'text': args[3], 'addr': os.environ.get('ANTIGRAVITY_LS_ADDRESS'), 'has_tok': bool(os.environ.get('ANTIGRAVITY_CSRF_TOKEN'))}}))\n"
            "    print(json.dumps({'response': {'sendMessage': {'recipientId': args[2]}}}), flush=True)\n"
            "    sys.exit(0)\n"
            f"Path({str(seen_log)!r}).write_text(json.dumps({{'argv': args, 'leaked': [k for k in os.environ if k.startswith('ANTIGRAVITY_')]}}))\n"
            "time.sleep(0.4)\n"
            "child_env = {**os.environ, "
            f"'ANTIGRAVITY_LS_ADDRESS': {server.address!r}, "
            "'ANTIGRAVITY_CSRF_TOKEN': 'pane-csrf-999', "
            f"'ANTIGRAVITY_CONVERSATION_ID': {conv_id!r}}}\n"
            "subprocess.run([os.environ['MV2_CLI'], 'report', '--phase', 'working', '--summary', 'ready'], env=child_env, check=True)\n"
            "print('? for shortcuts', flush=True)\n"
            # Like agy, keep rendering the idle statusLine, which is what wakes an idle session for queued messages.
            f"bridge = {str(Path(agy_bridge.__file__).resolve())!r}\n"
            f"idle = json.dumps({{'conversation_id': {conv_id!r}, 'agent_state': 'idle'}})\n"
            "while True:\n"
            "    subprocess.run([sys.executable, bridge, 'statusline'], input=idle, text=True, env=child_env, capture_output=True)\n"
            "    time.sleep(0.5)\n"
        )
        fake_agy.chmod(0o755)
        spec = read(self.root / 'harnesses' / 'agy' / 'harness.json')
        spec['settings']['executable'] = str(fake_agy)
        write(self.root / 'harnesses' / 'agy' / 'harness.json', spec)

        # Pre-start this test's isolated tmux server with global mouse explicitly off so the check below proves
        # mv2 turns mouse on for the agy session only without changing the global option, regardless of tmux's
        # own built-in default (off on <= 3.6, on on 3.8+).
        subprocess.run(
            ['tmux', '-S', str(self.socket), '-f', '/dev/null', 'new-session', '-d', '-s', 'mouse-baseline', 'cat'],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
        )
        subprocess.run(
            ['tmux', '-S', str(self.socket), 'set-option', '-g', 'mouse', 'off'],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
        )
        global_mouse_before = subprocess.run(
            ['tmux', '-S', str(self.socket), 'show-options', '-gv', 'mouse'],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(global_mouse_before, 'off')

        with patch.dict(os.environ, {'ANTIGRAVITY_CSRF_TOKEN': 'parent-secret', 'ANTIGRAVITY_CONVERSATION_ID': str(uuid4())}):
            started = lifecycle.start(self.root, 'agy-agent', 'do work', 'agy', socket_path=self.socket)
        agent_dir = self.root / 'state' / 'agents' / started['id']
        launch_id = started['runtime']['launch_id']
        launch_dir = agent_dir / 'launches' / launch_id

        # Queue a steer while startup_delivery is waiting (or immediately after).
        from multiverse.tools import send as send_tool
        send_tool.run(self.root, agent='agy-agent', text='held startup ping', delivery='steer')

        until(lambda: delivered_log.exists(), 15)
        # Session-scoped tmux mouse mode is enabled for the agy pane without changing global tmux options.
        session_mouse = subprocess.run(
            ['tmux', '-S', str(self.socket), 'show-options', '-v', '-t', started['runtime']['tmux']['session'], 'mouse'],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
        ).stdout.strip()
        global_mouse = subprocess.run(
            ['tmux', '-S', str(self.socket), 'show-options', '-gv', 'mouse'],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
        ).stdout.strip()
        baseline_mouse = subprocess.run(
            ['tmux', '-S', str(self.socket), 'show-options', '-v', '-t', 'mouse-baseline', 'mouse'],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(session_mouse, 'on')
        self.assertEqual(global_mouse, 'off')
        # The pre-existing sibling session keeps no session override (inherits global 'off').
        self.assertEqual(baseline_mouse, '')
        seen = read(seen_log)
        self.assertEqual(seen['leaked'], [])
        self.assertEqual(stat.S_IMODE((launch_dir / 'AGENTS.md').stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((launch_dir / 'settings.json').stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((launch_dir / '.agents' / 'hooks.json').stat().st_mode), 0o600)
        ls_file = launch_dir / 'agy-ls.json'
        self.assertTrue(ls_file.exists())
        self.assertEqual(stat.S_IMODE(ls_file.stat().st_mode), 0o600)

        delivered = read(delivered_log)
        self.assertEqual(delivered['conv'], conv_id)
        self.assertEqual(delivered['text'], agy_bridge.WAKE_PING)
        self.assertEqual(delivered['addr'], server.address)
        self.assertTrue(delivered['has_tok'])
        self.assertEqual(read(agent_dir / 'properties.json')['native_session_id'], conv_id)
        self.assertEqual(read(agent_dir / 'runtime.json')['native_bridge'], BRIDGE)
        # The wake turn's PreInvocation (fired here as agy would) injects the held message itself.
        env = {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': started['id'], 'MV2_LAUNCH_ID': launch_id}
        reply = agy_bridge.handle_hook('PreInvocation', {'conversationId': conv_id, 'invocationNum': 0}, env=env)
        self.assertEqual(len(reply['injectSteps']), 1)
        self.assertIn('held startup ping', reply['injectSteps'][0]['userMessage'])

        # Queue a follow-up, kill before any hook injects it, --check marks it failed, and --retry wakes
        # directly with --prompt-interactive on the first try (not promptless _queue_wake).
        saved_conv = self.work / '.gemini' / 'antigravity-cli' / 'conversations' / f'{conv_id}.db'
        saved_conv.parent.mkdir(parents=True, exist_ok=True)
        saved_conv.write_bytes(b'SQLite format 3\x00')
        send_tool.run(self.root, agent='agy-agent', text='wake after kill', delivery='follow-up')
        lifecycle.kill(self.root, started['id'])
        self.assertFalse(ls_file.exists())

        from multiverse.tools import deliver as deliver_tool
        checked = deliver_tool.run(self.root, agent='agy-agent', check=True)
        self.assertFalse(checked['ok'], checked)
        seen_log.unlink()
        retry_lines = []
        retried = deliver_tool.run(self.root, agent='agy-agent', retry=True, _present=retry_lines.append)
        self.assertTrue(retried['ok'], (retried, retry_lines))
        self.assertTrue(any('resuming it with your message' in line for line in retry_lines), retry_lines)
        self.assertFalse(any('first mv2 command' in line for line in retry_lines), retry_lines)
        until(lambda: seen_log.exists(), 15)
        wake_seen = read(seen_log)
        self.assertTrue(any(arg.startswith('--prompt-interactive=') and 'wake after kill' in arg
                            for arg in wake_seen['argv']), wake_seen['argv'])
        # The child can write seen_log before the runner publishes pid; wait before kill (see test_kill).
        until(lambda: (facts := agents.runtime(agent_dir)).get('launch_id') != launch_id
              and bool(facts.get('pid')), 15)
        lifecycle.kill(self.root, started['id'])

    def test_tmux_promptless_spawn_wait_becomes_ready_without_shell_callback(self):
        """A bridged Antigravity launch with no task/prompt never runs an mv2 command on its own, so --wait must
        succeed once the Antigravity UI starts rather than timing out; an unbound fresh launch still advises
        mv2 kill + mv2 deliver --retry, while a bound idle session before its first mv2 command queues visibly
        without failing and stays retryable after mv2 kill."""
        self._trust_workspace()
        conv_id = str(uuid4())
        fake_agy = self.root / 'harnesses' / 'agy' / 'fake-agy-idle'
        fake_agy.write_text(
            f"#!{sys.executable}\n"
            "import json, os, shlex, subprocess, sys, time\nfrom pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "if args == ['--version']:\n"
            "    print('agy 1.5.17', flush=True)\n"
            "    sys.exit(0)\n"
            "if '--settings' in args and not any(a.startswith('--prompt-interactive=') for a in args):\n"
            "    settings_path = Path(args[args.index('--settings') + 1])\n"
            "    cfg = json.loads(settings_path.read_text())\n"
            "    cmd = shlex.split(cfg['statusLine']['command'])\n"
            f"    subprocess.run(cmd, input=json.dumps({{'conversation_id': {conv_id!r}, 'agent_state': 'idle'}}), text=True, capture_output=True)\n"
            "print('? for shortcuts', flush=True)\n"
            "while True: time.sleep(0.5)\n"
        )
        fake_agy.chmod(0o755)
        spec = read(self.root / 'harnesses' / 'agy' / 'harness.json')
        spec['settings']['executable'] = str(fake_agy)
        write(self.root / 'harnesses' / 'agy' / 'harness.json', spec)

        started = lifecycle.start(self.root, 'agy-idle', '', 'agy', socket_path=self.socket, wait=True, wait_timeout=15)
        self.assertTrue(started['ok'], started)
        self.assertTrue(started['ready'], started)
        self.assertIsInstance(started['runtime'].get('pid'), int)
        self.assertTrue(any('first mv2 command' in n for n in started.get('notices', ())), started.get('notices'))
        agent_dir = self.root / 'state' / 'agents' / started['id']
        until(lambda: read(agent_dir / 'properties.json').get('native_session_id') == conv_id, 10)
        until(lambda: read(agent_dir / 'runtime.json').get('native_bridge') == BRIDGE, 10)
        # Sending to a bound idle session before any mv2 command queues visibly without failing.
        from multiverse.tools import deliver as deliver_tool, send as send_tool
        lines = []
        send_tool.run(self.root, agent='agy-idle', text='initial task', delivery='steer', _present=lines.append)
        line = '\n'.join(lines)
        self.assertIn('agy-idle has your message queued; its next turn has not started.', line)
        check_lines = []
        checked = deliver_tool.run(self.root, agent='agy-idle', check=True, _present=check_lines.append)
        self.assertTrue(checked['ok'], (checked, check_lines))
        self.assertTrue(any('queued for its next turn' in item for item in check_lines), check_lines)
        # Stopping the agent settles the undelivered queued message as failed so deliver --retry wakes it.
        saved_conv = self.work / '.gemini' / 'antigravity-cli' / 'conversations' / f'{conv_id}.db'
        saved_conv.parent.mkdir(parents=True, exist_ok=True)
        saved_conv.write_bytes(b'SQLite format 3\x00')
        lifecycle.kill(self.root, started['id'])
        after_kill = deliver_tool.run(self.root, agent='agy-idle', check=True)
        self.assertFalse(after_kill['ok'], after_kill)
        retry_lines = []
        retried = deliver_tool.run(self.root, agent='agy-idle', retry=True, _present=retry_lines.append)
        self.assertTrue(retried['ok'], (retried, retry_lines))
        self.assertTrue(any('resuming it with your message' in item for item in retry_lines), retry_lines)
        # deliver --retry wakes without --wait; wait for the runner to register pid before kill (see test_kill).
        until(lambda: (facts := agents.runtime(agent_dir)).get('launch_id') != started['runtime']['launch_id']
              and bool(facts.get('pid')), 15)
        lifecycle.kill(self.root, started['id'])


if __name__ == '__main__':
    unittest.main()
