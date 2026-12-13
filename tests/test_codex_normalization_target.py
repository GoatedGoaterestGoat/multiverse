"""Codex routing tests use release metadata and disposable settings only."""
from pathlib import Path
from dataclasses import replace
import unittest
from unittest.mock import patch

from isolation import isolate
from multiverse.harnesses.codex.normalization import cells, mcp, target
from multiverse.harnesses.codex.normalization.calls import tool_call


class CodexTargetTests(unittest.TestCase):
    def setUp(self):
        isolate(self)

    def test_catalog_mode_and_direct_only_exceptions(self):
        """The private run catalog strips Code Mode, and some ordinary tools only exist outside JS."""
        astra = target.resolve(model='gpt-6.3-astra', settings={'features': {'code_mode': False}})
        self.assertEqual((astra.tool_mode, astra.multi_agent_version), ('code_mode_only', 'v2'))
        self.assertTrue(astra.use_script(tool_call('exec_command', {}, 'c')))
        destination = target.resolve(model='gpt-6.1-terra', settings={'features': {'code_mode': False}})
        self.assertEqual(destination.tool_mode, 'code_mode_only')
        self.assertTrue(destination.standalone_web)
        self.assertEqual(destination.multi_agent_version, 'v2')
        for name, namespace, nested in [
                ('exec_command', None, True), ('apply_patch', None, True), ('curr_time', 'clock', True),
                ('sleep', 'clock', False), ('wait', None, False), ('exec', None, False),
                ('new_context', None, False), ('get_context_remaining', None, True),
                ('request_user_input_async', None, False), ('send_message_to_user_async', 'message_user', False),
                ('spawn_agent', 'collaboration', False), ('spawn_agent', 'multi_agent_v1', False),
                ('read', 'mcp__custom', True), ('run', 'web', True)]:
            with self.subTest(name=name, namespace=namespace):
                self.assertEqual(destination.use_script(tool_call(name, {}, 'c', namespace=namespace)), nested)
        self.assertFalse(destination.use_script({'type': 'web_search_call'}))
        self.assertFalse(destination.use_script({'type': 'tool_search_call'}))
        for version in ('v1', 'disabled'):
            legacy = replace(destination, multi_agent_version=version, nested_agents=True)
            self.assertFalse(legacy.use_script(tool_call('spawn_agent', {}, 'c', namespace='collaboration')))
        direct = target.resolve(model='gpt-5.5')
        self.assertFalse(direct.standalone_web)
        self.assertFalse(direct.use_script(tool_call('exec_command', {}, 'c')))

    def test_mcp_exposure_uses_raw_identity_and_encryption_markers(self):
        """A script loses encrypted field markers and cannot call direct-only Apps or servers."""
        settings = {'mcp_servers': {'example-server': {'omit_tools_from': ['code_mode']}},
                    'apps': {'app_1': {'omit_tools_from': ['code_mode']},
                             'app_2': {'omit_tools_from': ['deferred']}}}
        destination = target.resolve(model='gpt-6.1-terra', settings=settings)
        for binding, expected in [(mcp.Tool('example-server', 'fetch'), False),
                                  (mcp.Tool('codex_apps', 'fetch', 'app_1', 'One'), False),
                                  (mcp.Tool('codex_apps', 'fetch', 'app_2', 'Two'), True)]:
            namespace, name = mcp.callable_names([binding])[binding]
            call = tool_call(name, {}, 'c', namespace=namespace)
            self.assertEqual(destination.use_script(call, binding=binding), expected)
        settings['features'] = {'code_mode_only_strict_3p_tools': True}
        strict = target.resolve(model='gpt-6.1-terra', settings=settings)
        self.assertTrue(strict.use_script(tool_call('fetch', {}, 'c', namespace='mcp__example_server'),
                                          binding=mcp.Tool('example-server', 'fetch')))
        call = tool_call('fetch', {'value': 'opaque'}, 'c', namespace='mcp__codex_apps__two')
        call['encrypted_function_args'] = ['value']
        self.assertFalse(destination.use_script(call))
        self.assertFalse(strict.use_script(call))
        with self.assertRaisesRegex(ValueError, 'Encrypted'):
            cells.one_call(call, {})

    def test_profile_and_feature_overrides(self):
        """Nested feature tables and profile overrides must govern each conversion independently."""
        home = Path.home() / 'target'
        home.mkdir()
        environment = {'CODEX_HOME': str(home)}
        (home / 'config.toml').write_text('''
model = "gpt-6-luna"
profile = "destination"
[profiles.destination]
model = "gpt-5.5"
[features.code_mode]
enabled = true
direct_only_tool_namespaces = ["mcp__one"]
excluded_tool_namespaces = ["mcp__two"]
[features]
code_mode_tool_search = true
standalone_web_search = true
[features.send_message_to_user_async]
direct_only = false
''')
        destination = target.resolve(environment=environment)
        self.assertEqual((destination.model, destination.tool_mode), ('gpt-5.5', 'code_mode'))
        self.assertTrue(destination.standalone_web)
        self.assertTrue(destination.use_script({'type': 'tool_search_call'}))
        self.assertTrue(destination.use_script(tool_call('send_message_to_user_async', {}, 'c')))
        for server in ('mcp__one', 'mcp__two'):
            self.assertFalse(destination.use_script(tool_call('search', {}, 'c', namespace=server)))
        self.assertTrue(destination.use_script(tool_call('spawn_agent', {}, 'c', namespace='multi_agent_v1')))
        override = target.resolve(model='gpt-6-luna', settings={'web_search': 'disabled'}, environment=environment)
        self.assertFalse(override.standalone_web)
        self.assertTrue(override.use_script(tool_call('search', {}, 'c', namespace='mcp__one')))

    def test_model_controls_collaboration_and_async_namespace(self):
        """Catalog-selected V3 stays V3 when the shared multi-agent runtime is enabled."""
        catalog = {'models': [{'id': 'selected', 'default': True, 'tool_mode': 'code_mode_only',
                               'multi_agent_version': 'v3', 'multi_agent_tools_in_code_mode': True,
                               'deferred_message_user_tools': True}]}
        settings = {'features': {'multi_agent_v2': {'enabled': True, 'tool_namespace': 'agents'},
                                 'code_mode': {'direct_only_tool_namespaces': ['mcp__one']},
                                 'code_mode_only_strict_3p_tools': True}}
        with patch.object(target.models, 'table', return_value=catalog):
            destination = target.resolve(settings=settings)
        self.assertEqual((destination.multi_agent_version, destination.async_namespace), ('v3', 'message_user'))
        self.assertTrue(destination.use_script(tool_call('send_message', {}, 'c', namespace='agents')))
        self.assertTrue(destination.use_script(tool_call('query', {}, 'c', namespace='mcp__one')))
