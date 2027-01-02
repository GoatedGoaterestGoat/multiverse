"""Native MCP tool identities and the different model and display projections."""
import base64
from decimal import Decimal
import unittest
from unittest.mock import patch

from multiverse import normalized_transcript as n
from multiverse.harnesses.codex.normalization import calls, cells, display, mcp, media, target
from multiverse.harnesses.codex.normalization.context import Context


class BindingTest(unittest.TestCase):
    def test_encrypted_arguments_do_not_fall_back_to_display_or_plain_fields(self):
        """A sanitized UI copy must never replace an encrypted call or expose it on another account."""
        raw = '{ "x" : "opaque",  "extra": "🌌" }'
        native = {'arguments': raw, 'encrypted_function_args': ['x', 'nested.key']}
        display = {'arguments': {'x': 'sanitized'}}
        fields = mcp.argument_fields(dict(native, call_id='old-call'), display)
        self.assertEqual(set(fields), {'arguments_opaque'})
        data = fields['arguments_opaque']
        self.assertNotIn(b'old-call', data)
        matched = dict(source_format=mcp.ARGUMENTS_FORMAT, source_harness='codex', source_provider='openai',
                       source_account='account-a', provider='openai', account='account-a')
        lost = []
        self.assertEqual(mcp.restore_arguments(data, **matched, lost=lost), native)
        self.assertEqual(lost, [])
        for override in ({'account': 'account-b'}, {'provider': 'elsewhere'}, {'source_harness': 'foreign'},
                         {'source_format': 'unknown'}, {'account': None, 'source_account': None},
                         {'provider': '', 'source_provider': ''}):
            with self.subTest(override=override):
                lost = []
                restored = mcp.restore_arguments(data, **(matched | override), lost=lost)
                self.assertEqual(restored, {'arguments': '{}'})
                self.assertEqual(len(lost), 1)
                self.assertNotIn('opaque', lost[0])
        self.assertEqual(mcp.restore_arguments(b'{}', **matched, lost=[]), {'arguments': '{}'})
        self.assertEqual(mcp.argument_fields({'arguments': '{}', 'encrypted_function_args': []}, display),
                         {'arguments': {}})
        self.assertEqual(mcp.argument_fields({}, display), {'arguments': {'x': 'sanitized'}})
        with self.assertRaisesRegex(ValueError, 'encrypted MCP'):
            mcp.argument_fields({'encrypted_function_args': ['x']}, display)

    def test_target_catalog(self):
        """The target's environment, prefix settings and connector binding decide the callable name."""
        app = mcp.Tool('codex_apps', 'My Drive_search', 'drive-id', 'My Drive')
        docs = mcp.Tool('docs.a', 'get-file', environment_id='env-a')
        bindings = mcp.callable_names([app, docs], environment_qualified=True)
        self.assertEqual(bindings[app], ('mcp__codex_apps__my_drive', '_search'))
        self.assertEqual(bindings[docs], ('mcp__74afdff5f493__docs_a', 'get_file'))
        self.assertEqual(mcp.callable_names([docs], prefix=False)[docs], ('docs_a', 'get_file'))
        self.assertEqual(mcp.callable_names([app], non_prefixed_servers=['codex_apps'])[app],
                         ('codex_apps__my_drive', '_search'))
        self.assertEqual(mcp.identify('functions', 'mcp__docs__get_file'), mcp.Tool('docs', 'get_file'))
        self.assertEqual(mcp.identify('mcp__codex_apps__drive', 'search'),
                         mcp.Tool('codex_apps', 'search', app_name='drive'))
        self.assertIsNone(mcp.identify('goals', 'get_goal'))
        self.assertIsNone(mcp.identify(None, 'read_mcp_resource', {'server': 'docs', 'tool': 'read_mcp_resource'}))

    def test_collisions(self):
        """A collision suffix depends on raw names and stays stable across transcript order and repeats."""
        tools = [
            mcp.Tool('basic-server', 'lookup'), mcp.Tool('basic_server', 'query'),
            mcp.Tool('server', 'tool-name'), mcp.Tool('server', 'tool_name'),
            mcp.Tool('long' * 50, 'query'), mcp.Tool('server', 'long' * 50),
        ]
        bindings = mcp.callable_names(tools)
        self.assertEqual(bindings, mcp.callable_names([*reversed(tools), tools[0]]))
        self.assertEqual(bindings[tools[0]], ('mcp__basic_server_756d1be7d674', 'lookup'))
        self.assertEqual(bindings[tools[2]], ('mcp__server', 'tool_name_72d5533b71c6'))
        self.assertEqual(len(set(bindings.values())), len(tools))
        self.assertTrue(all(len('__'.join(value)) <= 128 for value in bindings.values()))


class McpOutputTest(unittest.TestCase):
    def test_blocks_and_encryption(self):
        """A single encrypted text block overrides structured content without swallowing adjacent media."""
        result = {'content': [
            {'type': 'text', 'text': 'first'},
            {'type': 'text', 'text': 'opaque', '_meta': {'codex/encryptedContent': True}},
            {'type': 'image', 'data': 'YQ==', 'mimeType': 'image/png', '_meta': {'codex/imageDetail': 'original'}},
            {'type': 'audio', 'data': 'data:audio/wav;base64,Yg=='},
            {'type': 'resource', 'resource': {'uri': 'doc:1', 'text': 'data'}},
            {'type': 'resource_link', 'uri': 'doc:2', 'name': 'file'},
        ], 'structuredContent': {'a': True}, '_meta': {'origin': 'test'}, 'isError': True}
        wire = mcp.render(result, Decimal('3.4567'))
        self.assertEqual(wire[0], {'type': 'input_text', 'text': 'Wall time: 3.4567 seconds\nOutput:'})
        self.assertEqual(wire[2], {'type': 'encrypted_content', 'encrypted_content': 'opaque'})
        self.assertEqual(wire[3]['image_url'], 'data:image/png;base64,YQ==')
        self.assertEqual(wire[4]['audio_url'], 'data:audio/wav;base64,Yg==')
        self.assertEqual(mcp.render(result, original_detail=False)[3]['detail'], 'high')
        visible = mcp.parse(wire)
        self.assertNotIn('isError', visible.result)
        self.assertEqual(visible.result['content'][4:], result['content'][4:])
        self.assertEqual(mcp.render(visible.result, visible.wall_time_seconds), wire)
        self.assertEqual(mcp.parse(wire, {'status': 'failed', 'result': result}).result, result)

    def test_omission_notices(self):
        """Omitted-item markers belong to the harness, but marker-like ciphertext must survive unchanged."""
        output = [
            {'type': 'input_text', 'text': 'Wall time: 0.0010 seconds\nOutput:'},
            {'type': 'input_text', 'text': 'ab…12 tokens truncated…yz'},
            {'type': 'encrypted_content', 'encrypted_content': '[omitted 1 text items ...]'},
            {'type': 'input_text', 'text': '[omitted 1 text items ...]'},
            {'type': 'input_text', 'text': '[omitted 2 audio items ...]'},
        ]
        result = mcp.parse(output)
        self.assertTrue(result.truncated)
        self.assertEqual(result.result['content'], [
            {'type': 'text', 'text': 'abyz'},
            {'type': 'text', 'text': '[omitted 1 text items ...]', '_meta': {'codex/encryptedContent': True}},
        ])

    def test_structured_and_partial_display(self):
        """Structured answers hide content blocks and the UI can later replace those blocks with a preview."""
        result = {'content': [{'type': 'text', 'text': 'server text'}], 'structuredContent': {'x': 0}}
        wire = mcp.render(result, Decimal('0.0123'))
        self.assertEqual(wire, 'Wall time: 0.0123 seconds\nOutput:\n{"x":0}')
        self.assertEqual(mcp.parse(wire).result, {'content': [], 'structuredContent': {'x': 0}})
        self.assertEqual(mcp.parse(wire, {'result': result}).result, result)
        preview = {'result': {'content': [{'type': 'text', 'text': 'Truncated tool output:\na…4 chars truncated…b'}]}}
        self.assertEqual(mcp.parse(wire, preview).result['content'], [])
        self.assertTrue(mcp.parse(None, preview).truncated)
        cut = mcp.parse('Wall time: 0.0123 seconds\nOutput:\n{"x":…20 tokens truncated…0}', {'result': result})
        self.assertTrue(cut.truncated)
        self.assertEqual(cut.result, {'content': [{'type': 'text', 'text': '{"x":0}'}]})
        self.assertIsNone(mcp.parse('aborted before dispatch'))

    def test_display_identity_and_failure(self):
        """Paginated arguments can be null and a failed call can represent either a server or a transport error."""
        item = mcp.display_item({'type': 'item_completed', 'item': {
            'type': 'McpToolCall', 'server': 'codex_apps', 'tool': 'Docs.read', 'connectorId': 'docs-id',
            'appName': 'Docs', 'arguments': None, 'status': 'failed',
            'error': {'message': 'a\n... MCP error truncated for persistence ...\nz'},
        }})
        self.assertEqual(mcp.identify('mcp__codex_apps__docs', '_read', item),
                         mcp.Tool('codex_apps', 'Docs.read', 'docs-id', 'Docs'))
        self.assertEqual(mcp.argument_fields({'arguments': '{"x":42}'}, item), {'arguments': {'x': 42}})
        self.assertEqual(mcp.argument_fields({'arguments': '{"bad":'}, item), {'raw_arguments': '{"bad":'})
        self.assertTrue(mcp.parse(None, item).truncated)
        output = mcp.render({'content': [{'type': 'text', 'text': 'all the way to z'}]})
        parsed = mcp.parse(output, item)
        self.assertEqual(parsed.error, 'all the way to z')
        self.assertIsNone(parsed.result)
        self.assertIsNone(parsed.wall_time_seconds)
        legacy = mcp.display_item({'type': 'mcp_tool_call_end', 'call_id': 'c',
                                   'invocation': {'server': 'a', 'tool': 'b', 'environment_id': 'e'},
                                   'duration': {'secs': 1, 'nanos': 2400000},
                                   'result': {'Ok': {'content': [], 'isError': True}}})
        server_error = mcp.parse(None, legacy)
        self.assertEqual(server_error.result, {'content': [], 'isError': True})
        self.assertEqual(server_error.wall_time_seconds, Decimal('1.0024'))
        self.assertEqual(mcp.identify(None, 'old', legacy), mcp.Tool('a', 'b', environment_id='e'))

    def test_resources(self):
        """The three resource helpers use different JSON fields and no timing block, even on empty pages."""
        for name, body in (
            ('list_mcp_resources', {'server': 'docs', 'resources': [], 'nextCursor': 'xyz'}),
            ('list_mcp_resource_templates', {
                'resourceTemplates': [{'server': 's', 'name': 'file', 'uriTemplate': 'doc:{id}'}],
                'deferredServers': [{'server': 's', 'environment_id': 'env'}],
            }),
            ('read_mcp_resource', {'server': 's', 'uri': 'doc:1', '_meta': {'extra': 1},
                                   'contents': [{'uri': 'doc:2', 'blob': 'YQ=='}, {'uri': 'doc:3', 'text': ''}]}),
        ):
            with self.subTest(name=name):
                text = mcp.render_resource(name, body)
                self.assertTrue(text.startswith('{'))
                self.assertEqual(mcp.parse_resource(name, text), body)
                self.assertIsNone(mcp.parse_resource(name, text[:-1]))


def _make_target(*, tool_mode='direct', direct_servers=(), direct_connectors=(), strict_third_party=False):
    return target.Target(
        model='gpt-6.1-terra', provider='openai', tool_mode=tool_mode,
        multi_agent_version='v1', agent_namespace='collaboration', nested_agents=False,
        async_namespace=None, nested_messages=False, nested_search=False, standalone_web=False,
        direct_namespaces=frozenset(), direct_servers=frozenset(direct_servers),
        direct_connectors=frozenset(direct_connectors), strict_third_party=strict_third_party,
    )


def _fake_read_parts(content, *, ctx):
    parts = []
    for block in content:
        kind = block.get('type')
        if kind == 'input_text':
            parts.append(n.TextPart(text=block['text']))
        elif kind == 'input_image':
            inline = media.inline_data(block)
            if inline is None:
                parts.append(n.ImagePart(file_id=block['file_id'], detail=block.get('detail')))
            else:
                mime, data = inline
                parts.append(n.ImagePart(mime_type=mime, data=data, detail=block.get('detail'), size_bytes=len(data)))
        elif kind == 'input_audio':
            inline = media.inline_data(block)
            if inline is None:
                parts.append(n.AudioPart(file_id=block['file_id']))
            else:
                mime, data = inline
                parts.append(n.AudioPart(mime_type=mime, data=data, size_bytes=len(data)))
    return tuple(parts)


def _fake_write_parts(parts, *, ctx):
    blocks = []
    for part in parts:
        if isinstance(part, n.TextPart):
            blocks.append({'type': 'input_text', 'text': part.text})
        elif isinstance(part, n.ImagePart):
            if part.missing:
                ctx.lost.append(f'Missing image omitted: {part.path}')
                blocks.append({'type': 'input_text', 'text': media.omission_text('image/png', path=part.path, missing=True)})
            elif part.file_id and part.data is None:
                blocks.append({'type': 'input_image', 'file_id': part.file_id})
            else:
                blocks.append(media.inline_part(part.mime_type or 'image/png', part.data, detail=part.detail))
        elif isinstance(part, n.AudioPart):
            if part.missing:
                ctx.lost.append(f'Missing audio omitted: {part.path}')
                blocks.append({'type': 'input_text', 'text': media.omission_text('audio/wav', path=part.path, missing=True)})
            elif part.file_id and part.data is None:
                blocks.append({'type': 'input_audio', 'file_id': part.file_id})
            else:
                blocks.append(media.inline_part(part.mime_type or 'audio/wav', part.data))
        elif isinstance(part, n.FilePart):
            ctx.lost.append(f'Unsupported file omitted: {part.mime_type}')
            blocks.append({'type': 'input_text', 'text': media.omission_text(part.mime_type or 'application/pdf', path=part.path)})
    return blocks


class McpReadWriteTest(unittest.TestCase):
    def test_roundtrip_ordered_blocks_encryption_and_app_view(self):
        """Ordered blocks, encrypted arguments/results, and app widget views must round-trip only on matching provenance."""
        raw_args = '{"secret":"ciphertext-arg"}'
        call = {
            'type': 'function_call', 'call_id': 'c1', 'namespace': 'mcp__codex_apps__my_drive',
            'name': '_search', 'arguments': raw_args, 'encrypted_function_args': ['secret'],
        }
        server_result = {
            'content': [
                {'type': 'text', 'text': 'before'},
                {'type': 'text', 'text': 'ciphertext-result', '_meta': {'codex/encryptedContent': True}},
                {'type': 'image', 'data': base64.b64encode(b'\x89PNG').decode(), 'mimeType': 'image/png',
                 '_meta': {'codex/imageDetail': 'original'}},
                {'type': 'audio', 'data': base64.b64encode(b'RIFF').decode(), 'mimeType': 'audio/wav'},
                {'type': 'resource', 'resource': {'uri': 'doc:1', 'mimeType': 'text/plain', 'text': 'body'}},
                {'type': 'resource', 'resource': {'uri': 'doc:2', 'mimeType': 'application/octet-stream',
                                                  'blob': base64.b64encode(b'\x01\x02').decode()}},
                {'type': 'resource_link', 'uri': 'doc:3', 'name': 'readme', 'description': 'desc',
                 'mimeType': 'text/markdown'},
            ],
            'structuredContent': {'ok': False},
            '_meta': {'trace': 7},
            'isError': True,
        }
        wire = mcp.render(server_result, Decimal('1.2500'))
        output = {'type': 'function_call_output', 'call_id': 'c1', 'output': wire}
        app_view = {'connectorId': 'drive-id', 'appName': 'My Drive', 'linkId': 'lnk-1',
                    'mcpAppResourceUri': 'ui://drive', 'mcpAppUi': {'resourceUri': 'ui://drive'}}
        item = display.mcp('c1', 'codex_apps', 'My Drive_search', {'secret': 'sanitized'},
                           result=server_result, duration_ms=1250, environment_id='env-1', app_view=app_view)

        read_ctx = Context(cwd='/work', model='gpt-6.1-terra', provider='openai', account='acct-a')
        action = mcp.read(call, output, item, ctx=read_ctx)
        self.assertIsNotNone(action)
        self.assertEqual(read_ctx.lost, [])
        args = action.call.arguments
        self.assertIsInstance(args, n.McpCallArgs)
        self.assertEqual((args.server, args.tool, args.connector_id, args.connector_name, args.environment_id),
                         ('codex_apps', 'My Drive_search', 'drive-id', 'My Drive', 'env-1'))
        self.assertIsNone(args.arguments)
        self.assertIsNotNone(args.arguments_opaque)
        self.assertEqual(args.arguments_opaque.format, mcp.ARGUMENTS_FORMAT)
        detail = action.result.detail
        self.assertEqual(detail.outcome, 'tool_error')
        self.assertEqual(detail.duration_ms, 1250)
        self.assertEqual(detail.structured_content, {'ok': False})
        self.assertEqual(detail.meta, {'trace': 7})
        self.assertIsNotNone(detail.app_view)
        parts = action.result.content
        self.assertEqual([type(p) for p in parts], [
            n.TextPart, n.OpaquePayload, n.ImagePart, n.AudioPart,
            n.ResourcePart, n.ResourcePart, n.ResourceLinkPart,
        ])
        self.assertEqual(parts[0].text, 'before')
        self.assertEqual(parts[1].format, mcp.CONTENT_FORMAT)
        self.assertEqual((parts[2].data, parts[2].detail), (b'\x89PNG', 'original'))
        self.assertEqual(parts[3].data, b'RIFF')
        self.assertEqual(parts[4].text, 'body')
        self.assertEqual(parts[5].data, b'\x01\x02')
        self.assertEqual((parts[6].uri, parts[6].name, parts[6].description), ('doc:3', 'readme', 'desc'))

        # Same account + provider restores encrypted arguments, encrypted result block and widget view.
        same_ctx = Context(cwd='/work', model='gpt-6.1-terra', provider='openai', account='acct-a',
                           target=_make_target(tool_mode='code_mode'))
        with patch.object(media, 'write_parts', _fake_write_parts, create=True):
            natives = mcp.write(action.call, action.result, ctx=same_ctx)
        self.assertEqual(same_ctx.lost, [])
        self.assertEqual(len(natives), 1)
        native = natives[0]
        self.assertEqual(native.call['arguments'], raw_args)
        self.assertEqual(native.call['encrypted_function_args'], ['secret'])
        self.assertIsNone(native.nested)
        self.assertEqual(native.output, wire)
        self.assertIsNone(native.item['arguments'])
        self.assertEqual(native.item['status'], 'failed')
        self.assertEqual(native.item['mcpAppResourceUri'], 'ui://drive')
        self.assertEqual(native.item['result']['isError'], True)

        # Foreign account must never leak encrypted arguments, encrypted result, or widget metadata.
        other_ctx = Context(cwd='/work', model='gpt-6.1-terra', provider='openai', account='acct-b',
                            target=_make_target(tool_mode='direct'))
        with patch.object(media, 'write_parts', _fake_write_parts, create=True):
            other_natives = mcp.write(action.call, action.result, ctx=other_ctx)
        other = other_natives[0]
        self.assertNotIn('encrypted_function_args', other.call)
        self.assertEqual(other.call['arguments'], '{}')
        self.assertNotIn('ciphertext-arg', str(other))
        self.assertNotIn('ciphertext-result', str(other))
        self.assertNotIn('mcpAppResourceUri', other.item)
        self.assertEqual(other.item['result']['content'][1],
                         {'type': 'text', 'text': 'Result lost in transcript; call the tool again if you need it.'})
        self.assertEqual(len(other_ctx.lost), 3)

    def test_code_mode_binding_direct_connectors_and_servers(self):
        """target.use_script must consult the raw mcp.Tool binding for direct servers and connectors."""
        app_call = n.ToolCall(call_id='c1', arguments=n.McpCallArgs(
            server='codex_apps', tool='My Drive_search', connector_id='drive-id', connector_name='My Drive',
            arguments={'q': 'x'},
        ))
        srv_call = n.ToolCall(call_id='c2', arguments=n.McpCallArgs(
            server='my-server', tool='lookup', arguments={'id': 1},
        ))
        result = n.ToolResult(call_id='c1', detail=n.McpCallDetail(outcome='ok', structured_content={'n': 1}),
                              content=(n.TextPart(text='hello'),))

        ctx_direct_conn = Context(cwd='/work', target=_make_target(tool_mode='code_mode', direct_connectors=('drive-id',)))
        native_conn = mcp.write(app_call, result, ctx=ctx_direct_conn)[0]
        self.assertIsNone(native_conn.nested)

        ctx_direct_srv = Context(cwd='/work', target=_make_target(tool_mode='code_mode', direct_servers=('my-server',)))
        native_srv = mcp.write(srv_call, n.ToolResult(call_id='c2', detail=result.detail, content=result.content),
                               ctx=ctx_direct_srv)[0]
        self.assertIsNone(native_srv.nested)

        ctx_nested = Context(cwd='/work', target=_make_target(tool_mode='code_mode'))
        native_nested = mcp.write(srv_call, n.ToolResult(call_id='c2', detail=result.detail, content=result.content),
                                  ctx=ctx_nested)[0]
        self.assertEqual(native_nested.nested, {'content': [{'type': 'text', 'text': 'hello'}], 'structuredContent': {'n': 1}})
        script, script_out = cells.one_call(native_nested.call, native_nested.nested, wall_time_ms=50)
        self.assertIn('for (const block of result.content) content(block)', script['input'])
        self.assertEqual(script_out['type'], 'custom_tool_call_output')

    def test_unanswered_raw_error_backgrounded_and_standalone_display(self):
        """Paired missing output stays None, standalone and legacy items decode, and unsupported tools return None."""
        ctx = Context(cwd='/work', provider='openai', account='acct-a')
        call = {'type': 'function_call', 'call_id': 'c1', 'namespace': 'mcp__docs', 'name': 'get', 'arguments': '{"id":1}'}
        disp = display.mcp('c1', 'docs', 'get', {'id': 1}, error='boom', duration_ms=10)

        # Paired call with missing output (unanswered or interrupted): result stays None even if display exists.
        unanswered = mcp.read(call, None, disp, ctx=ctx)
        self.assertIsNotNone(unanswered)
        self.assertIsNone(unanswered.result)

        # Standalone legacy mcp_tool_call_end display item (call=None).
        legacy = {
            'type': 'mcp_tool_call_end', 'call_id': 'leg-1',
            'invocation': {'server': 'docs', 'tool': 'get', 'arguments': {'id': 2}},
            'duration': {'secs': 0, 'nanos': 50_000_000},
            'link_id': 'l1', 'read_only_hint': True,
            'result': {'Err': 'transport failed'},
        }
        standalone = mcp.read(None, None, legacy, ctx=ctx)
        self.assertEqual(standalone.call.call_id, 'leg-1')
        self.assertEqual(standalone.result.detail.outcome, 'error')
        self.assertEqual(standalone.result.detail.duration_ms, 50)
        self.assertEqual(standalone.result.content, (n.TextPart(text='transport failed'),))
        self.assertIsNotNone(standalone.result.detail.app_view)

        # Standalone in-progress item leaves result None.
        in_prog = {'type': 'McpToolCall', 'id': 'p1', 'server': 'docs', 'tool': 'get', 'arguments': {}, 'status': 'in_progress'}
        self.assertIsNone(mcp.read(None, None, in_prog, ctx=ctx).result)

        # Unknown/unframed result preserved as raw.
        raw_action = mcp.read(call, {'type': 'function_call_output', 'call_id': 'c1', 'output': 'unframed text'}, None, ctx=ctx)
        self.assertEqual(raw_action.result.detail.outcome, 'raw')
        self.assertEqual(raw_action.result.content, (n.TextPart(text='unframed text'),))

        # Framed MCP output containing a file_id image uses media.read_parts without dropping blocks.
        framed_file_id = [
            {'type': 'input_text', 'text': 'Wall time: 0.1000 seconds\nOutput:'},
            {'type': 'input_text', 'text': 'caption'},
            {'type': 'input_image', 'file_id': 'file_img_1', 'detail': 'high'},
        ]
        with patch.object(media, 'read_parts', _fake_read_parts, create=True):
            file_action = mcp.read(call, {'type': 'function_call_output', 'call_id': 'c1', 'output': framed_file_id}, None, ctx=ctx)
        self.assertEqual(file_action.result.detail.outcome, 'ok')
        self.assertEqual(file_action.result.detail.duration_ms, 100)
        self.assertEqual(file_action.result.content, (
            n.TextPart(text='caption'),
            n.ImagePart(file_id='file_img_1', detail='high'),
        ))

        # Backgrounded foreign MCP call writes a native call with neutral still-running result and loss.
        bg_ctx = Context(cwd='/work', target=_make_target(tool_mode='direct'))
        bg_call = n.ToolCall(call_id='bg1', arguments=n.McpCallArgs(server='docs', tool='index', arguments={}))
        bg_res = n.ToolResult(call_id='bg1', detail=n.McpCallDetail(outcome='backgrounded', task_id='t-9'))
        bg_native = mcp.write(bg_call, bg_res, ctx=bg_ctx)[0]
        self.assertIn('still running', bg_native.item['result']['content'][0]['text'])
        self.assertTrue(bg_ctx.lost)

        # Non-MCP calls and Claude-only MCP tools return None.
        self.assertIsNone(mcp.read({'type': 'function_call', 'call_id': 'x', 'name': 'exec_command', 'arguments': '{}'}, None, None, ctx=ctx))
        for claude_args in (
            n.McpAuthenticateArgs(server='s', action='start'),
            n.McpEnableArgs(family='f'),
            n.McpTaskControlArgs(action='check', task_id='1'),
            n.McpWaitForServersArgs(servers=('s',)),
            n.McpRefreshToolsArgs(),
            n.McpRegistryArgs(action='list'),
            n.McpReadResourceDirArgs(server='s', uri='u'),
        ):
            self.assertIsNone(mcp.write(n.ToolCall(call_id='cl', arguments=claude_args), None, ctx=bg_ctx))

    def test_media_conversion_and_loss_on_write(self):
        """Unsupported files, file_id-only images, and contentless resources degrade to text with recorded losses."""
        ctx = Context(cwd='/work', target=_make_target(tool_mode='direct'))
        call = n.ToolCall(call_id='m1', arguments=n.McpCallArgs(server='docs', tool='fetch', arguments={}))
        res = n.ToolResult(
            call_id='m1',
            detail=n.McpCallDetail(outcome='ok', saved_path='/tmp/spilled.txt'),
            content=(
                n.FilePart(mime_type='application/pdf', path='/a/b.pdf'),
                n.ImagePart(file_id='file_only', mime_type='image/png', path='/a/pic.png'),
                n.ResourcePart(uri='res://empty', mime_type='text/plain', path='/a/missing.txt', missing=True),
            ),
        )
        with patch.object(media, 'write_parts', _fake_write_parts, create=True):
            native = mcp.write(call, res, ctx=ctx)[0]
        blocks = native.item['result']['content']
        self.assertEqual(blocks[0]['type'], 'text')
        self.assertIn('/a/b.pdf', blocks[0]['text'])
        self.assertEqual(blocks[1]['type'], 'text')
        self.assertIn('/a/pic.png', blocks[1]['text'])
        self.assertEqual(blocks[2]['type'], 'resource')
        self.assertIn('/a/missing.txt', blocks[2]['resource']['text'])
        self.assertEqual(len(ctx.lost), 4)

    def test_transport_error_unframed_roundtrip(self):
        """Real Codex MCP transport errors are unframed strings and must never misread as raw or write framed."""
        read_ctx = Context(cwd='/work', provider='openai', account='acct-a')
        call = {'type': 'function_call', 'call_id': 'e1', 'namespace': 'mcp__docs', 'name': 'get', 'arguments': '{}'}
        full_err = 'tool call error: upstream disconnected ' + ('x' * 100)
        out = {'type': 'function_call_output', 'call_id': 'e1', 'output': full_err}
        disp = display.mcp('e1', 'docs', 'get', {}, error='tool call error: upstream\n... MCP error truncated for persistence ...\n',
                           duration_ms=25)

        # Unframed transport error with display prefers uncapped wire error and keeps duration_ms.
        paired = mcp.read(call, out, disp, ctx=read_ctx)
        self.assertEqual(paired.result.detail.outcome, 'error')
        self.assertEqual(paired.result.detail.duration_ms, 25)
        self.assertEqual(paired.result.content, (n.TextPart(text=full_err),))

        # Unframed transport error with no display item still classifies as error.
        no_disp = mcp.read(call, out, None, ctx=read_ctx)
        self.assertEqual(no_disp.result.detail.outcome, 'error')
        self.assertEqual(no_disp.result.content, (n.TextPart(text=full_err),))

        # Unframed arbitrary error text with failed display item classifies as error.
        other_out = {'type': 'function_call_output', 'call_id': 'e1', 'output': 'connection refused'}
        other_disp = display.mcp('e1', 'docs', 'get', {}, error='connection refused', duration_ms=10)
        other_paired = mcp.read(call, other_out, other_disp, ctx=read_ctx)
        self.assertEqual(other_paired.result.detail.outcome, 'error')
        self.assertEqual(other_paired.result.content, (n.TextPart(text='connection refused'),))

        # Writing outcome=error emits unframed plain text (never an Output: header).
        write_ctx = Context(cwd='/work', target=_make_target(tool_mode='direct'))
        native = mcp.write(paired.call, paired.result, ctx=write_ctx)[0]
        self.assertEqual(native.output, full_err)
        self.assertNotIn('Output:', native.output)
        self.assertIsNone(native.nested)
        self.assertEqual(native.item['status'], 'failed')
        self.assertEqual(native.item['error']['message'], full_err)
        # Reading written error back without display never misclassifies as ok.
        roundtrip_no_disp = mcp.read(native.call, calls.tool_output(native.call, native.output), None, ctx=read_ctx)
        self.assertEqual(roundtrip_no_disp.result.detail.outcome, 'error')

    def test_target_mcp_naming_invalid_raw_args_and_code_mode_raw_media(self):
        """MCP naming honors target prefix/non_prefixed_servers, invalid raw args skip script nesting, and raw media stays structured."""
        class _TargetWithPrefix:
            def __init__(self, base, *, mcp_prefix=True, non_prefixed_servers=()):
                self._base = base
                self.mcp_prefix = mcp_prefix
                self.non_prefixed_servers = frozenset(non_prefixed_servers)

            def __getattr__(self, item):
                return getattr(self._base, item)

        base = _make_target(tool_mode='code_mode')
        call = n.ToolCall(call_id='np1', arguments=n.McpCallArgs(server='history', tool='search', arguments={'q': 'a'}))
        res = n.ToolResult(call_id='np1', detail=n.McpCallDetail(outcome='ok'), content=(n.TextPart(text='ok'),))

        ctx_no_prefix = Context(cwd='/work', target=_TargetWithPrefix(base, mcp_prefix=False))
        self.assertEqual(mcp.write(call, res, ctx=ctx_no_prefix)[0].call['namespace'], 'history')

        ctx_srv_exempt = Context(cwd='/work', target=_TargetWithPrefix(base, non_prefixed_servers=('history',)))
        self.assertEqual(mcp.write(call, res, ctx=ctx_srv_exempt)[0].call['namespace'], 'history')

        # Invalid JSON raw_arguments must NOT produce nested Code Mode payload.
        bad_call = n.ToolCall(call_id='bad1', arguments=n.McpCallArgs(server='docs', tool='get', raw_arguments='{"bad":'))
        bad_ctx = Context(cwd='/work', target=base)
        bad_native = mcp.write(bad_call, n.ToolResult(call_id='bad1', detail=n.McpCallDetail(outcome='ok'),
                                                      content=(n.TextPart(text='ok'),)), ctx=bad_ctx)[0]
        self.assertIsNone(bad_native.nested)

        # Raw outcome with non-text media under Code Mode emits CallToolResult content blocks (not JSON-stringified list).
        png = b'\x89PNG\r\n\x1a\n'
        raw_call = n.ToolCall(call_id='raw1', arguments=n.McpCallArgs(server='docs', tool='get', arguments={}))
        raw_res = n.ToolResult(call_id='raw1', detail=n.McpCallDetail(outcome='raw'),
                               content=(n.TextPart(text='hi'), n.ImagePart(mime_type='image/png', data=png, detail='high')))
        raw_ctx = Context(cwd='/work', target=base)
        with patch.object(media, 'write_parts', _fake_write_parts, create=True):
            raw_native = mcp.write(raw_call, raw_res, ctx=raw_ctx)[0]
        self.assertIsInstance(raw_native.nested, dict)
        script, script_out = cells.one_call(raw_native.call, raw_native.nested)
        self.assertIn('for (const block of result.content) content(block)', script['input'])
        self.assertEqual(script_out['output'][2]['type'], 'input_image')

        # Raw outcome with file_id image under Code Mode stays direct (nested=None) with no false loss.
        fid_res = n.ToolResult(call_id='raw1', detail=n.McpCallDetail(outcome='raw'),
                               content=(n.ImagePart(file_id='f1', mime_type='image/png'),))
        fid_ctx = Context(cwd='/work', target=base)
        with patch.object(media, 'write_parts', _fake_write_parts, create=True):
            fid_native = mcp.write(raw_call, fid_res, ctx=fid_ctx)[0]
        self.assertEqual(fid_ctx.lost, [])
        self.assertIsNone(fid_native.nested)
        self.assertEqual(fid_native.output, [{'type': 'input_image', 'file_id': 'f1'}])


class McpResourceReadWriteTest(unittest.TestCase):
    def test_deferred_resource_namespace_requires_helper_evidence(self):
        """A non-prefixed MCP server can own both the namespace and the three tool names."""
        ctx = Context(cwd='/work')
        name = 'list_mcp_resources'
        call = calls.tool_call(name, {}, 'r', namespace='mcp_utils')
        body = '{"resources":[]}'
        out = calls.tool_output(call, body)
        self.assertEqual(mcp.read(call, out, None, ctx=ctx).call.tool, 'mcp_list_resources')
        self.assertIsNone(mcp.read(call, None, None, ctx=ctx))
        encrypted = dict(call, arguments='{"server":"opaque"}', encrypted_function_args=['server'])
        self.assertIsNone(mcp.read(encrypted, out, None, ctx=ctx))
        self.assertIsNone(mcp.read(call, calls.tool_output(call, 'unexpected'), None, ctx=ctx))
        result = {'content': [{'type': 'text', 'text': body}]}
        item = display.mcp('r', 'mcp_utils', name, {}, result=result)
        framed = calls.tool_output(call, mcp.render(result))
        for output in (framed, out, None):
            action = mcp.read(call, output, item, ctx=ctx)
            self.assertEqual((action.call.tool, action.call.arguments.server), ('mcp_call', 'mcp_utils'))
        other = display.mcp('r', 'codex', name, {}, result=result)
        self.assertEqual(mcp.read(call, framed, other, ctx=ctx).call.tool, 'mcp_call')
        self.assertEqual(mcp.read(call, out, dict(other, id='old'), ctx=ctx).call.tool, 'mcp_call')
        ctx.non_prefixed_servers = ('mcp_utils',)
        self.assertEqual(mcp.read(call, out, None, ctx=ctx).call.tool, 'mcp_call')

    def test_resource_namespace_follows_target_and_yields_to_an_mcp_server(self):
        """Deferral is selected by the destination model and disabled by a callable namespace collision."""
        call = n.ToolCall(call_id='a', arguments=n.McpListResourcesArgs())
        bundled = target.resolve(model='gpt-6.1-terra', settings={})
        self.assertIsNone(bundled.resource_namespace)
        native, = mcp.write(call, None, ctx=Context(cwd='/work', target=bundled))
        self.assertNotIn('namespace', native.call)

        model = {'id': 'fixture', 'default': True, 'deferred_mcp_resource_tools': True}
        with patch.object(target.models, 'table', return_value={'models': [model]}):
            for features, expected in (
                    ({}, 'mcp_utils'), ({'non_prefixed_mcp_tool_names': True}, None),
                    ({'non_prefixed_mcp_tool_names': {'enabled': True, 'server_names': ['mcp-utils']}}, None)):
                settings = {'features': features, 'mcp_servers': {'mcp_utils': {}}}
                ctx = Context(cwd='/work', target=target.resolve(settings=settings))
                self.assertEqual(mcp.write(call, None, ctx=ctx)[0].call.get('namespace'), expected)
            ctx = Context(cwd='/work', target=target.resolve(settings={}))
            ctx.mcp_names[mcp.Tool('mcp_utils', 'other')] = ('mcp_utils', 'other')
            self.assertNotIn('namespace', mcp.write(call, None, ctx=ctx)[0].call)

    def test_deferred_helper_can_query_a_prefixed_server_named_mcp_utils(self):
        """With prefixes enabled the server owns mcp__mcp_utils and the helper still owns mcp_utils."""
        model = {'id': 'fixture', 'default': True, 'deferred_mcp_resource_tools': True}
        for server in ('mcp_utils', 'mcp-utils'):
            with patch.object(target.models, 'table', return_value={'models': [model]}):
                ctx = Context(cwd='/work', target=target.resolve(settings={'mcp_servers': {server: {}}}))
            call = n.ToolCall(call_id='a', arguments=n.McpListResourcesArgs(server=server))
            result = n.ToolResult(call_id='a', detail=n.McpListResourcesDetail(outcome='ok', resources=()))
            native, = mcp.write(call, result, ctx=ctx)
            self.assertEqual(native.call['namespace'], 'mcp_utils')
            output = calls.tool_output(native.call, native.output)
            self.assertEqual(mcp.read(native.call, output, native.item, ctx=ctx).call, call)
            for other in (None, calls.tool_output(native.call, 'Output:\n' + native.output)):
                self.assertEqual(mcp.read(native.call, other, native.item, ctx=ctx).call.tool, 'mcp_call')

    def test_resource_helpers_roundtrip_and_standalone_display(self):
        """All three Codex resource helpers round-trip paired and standalone display items without misclassifying errors."""
        read_ctx = Context(cwd='/work', provider='openai', account='acct-a')
        write_ctx = Context(cwd='/work', provider='openai', account='acct-a', target=_make_target(tool_mode='direct'))

        cases = [
            (
                'list_mcp_resources',
                {'server': 'docs', 'cursor': 'p1', 'environment_id': 'env1'},
                {'server': 'docs', 'environment_id': 'env1', 'nextCursor': 'p2',
                 'deferredServers': [{'server': 'extra', 'environment_id': 'env1'}],
                 'resources': [{'server': 'docs', 'uri': 'doc:1', 'name': 'One', 'title': 'T1',
                                'description': 'D1', 'mimeType': 'text/plain', 'size': 42}]},
                'mcp_list_resources',
            ),
            (
                'list_mcp_resource_templates',
                {'cursor': None},
                {'resourceTemplates': [{'server': 'docs', 'uriTemplate': 'doc:{id}', 'name': 'Doc',
                                        'description': 'Template', 'mimeType': 'text/markdown'}]},
                'mcp_list_resource_templates',
            ),
            (
                'read_mcp_resource',
                {'server': 'docs', 'uri': 'doc:1', 'environment_id': 'env1'},
                {'server': 'docs', 'environment_id': 'env1', 'uri': 'doc:1', '_meta': {'v': 1},
                 'contents': [
                     {'uri': 'doc:1', 'mimeType': 'text/plain', 'text': 'hello'},
                     {'uri': 'doc:2', 'mimeType': 'application/octet-stream',
                      'blob': base64.b64encode(b'\xde\xad').decode()},
                 ]},
                'mcp_read_resource',
            ),
        ]
        for native_name, raw_args, body, norm_tool in cases:
            with self.subTest(tool=native_name):
                clean_args = {k: v for k, v in raw_args.items() if v is not None}
                call = calls.tool_call(native_name, clean_args, 'r1')
                wire = mcp.render_resource(native_name, body)
                out = calls.tool_output(call, wire)
                item = display.mcp('r1', clean_args.get('server', 'codex'), native_name, clean_args,
                                   result={'content': [{'type': 'text', 'text': wire}]},
                                   environment_id=clean_args.get('environment_id'))

                paired = mcp.read(call, out, item, ctx=read_ctx)
                self.assertEqual(paired.call.tool, norm_tool)
                self.assertEqual(paired.result.detail.outcome, 'ok')

                deferred = dict(call, namespace='mcp_utils')
                self.assertEqual(mcp.read(deferred, out, item, ctx=read_ctx), paired)
                self.assertEqual(mcp.read(deferred, out, None, ctx=read_ctx), paired)
                self.assertEqual(mcp.read(deferred, None, item, ctx=read_ctx).call, paired.call)

                # Standalone McpToolCall display item (from Code Mode) decodes to the same normalized tool.
                standalone = mcp.read(None, None, item, ctx=read_ctx)
                self.assertEqual(standalone.call.tool, norm_tool)
                self.assertEqual(standalone.result.detail, paired.result.detail)
                self.assertEqual(standalone.result.content, paired.result.content)

                # Unanswered paired call leaves result None.
                self.assertIsNone(mcp.read(call, None, item, ctx=read_ctx).result)

                # Write back produces valid Codex resource output and display item.
                native = mcp.write(paired.call, paired.result, ctx=write_ctx)[0]
                self.assertEqual(native.call['name'], native_name)
                self.assertNotIn('namespace', native.call)
                self.assertEqual(mcp.parse_resource(native_name, native.output), body)
                self.assertEqual(native.item['tool'], native_name)

        # Error and raw classification on resource helpers.
        err_call = calls.tool_call('read_mcp_resource', {'server': 'docs', 'uri': 'doc:bad'}, 'r2')
        err_action = mcp.read(err_call, calls.tool_output(err_call, 'resources/read failed: not found'), None, ctx=read_ctx)
        self.assertEqual(err_action.result.detail.outcome, 'error')
        raw_action = mcp.read(err_call, calls.tool_output(err_call, 'unexpected plain output'), None, ctx=read_ctx)
        self.assertEqual(raw_action.result.detail.outcome, 'raw')
        # read_mcp_resource without required server/uri falls back to foreign writer.
        self.assertIsNone(mcp.write(n.ToolCall(call_id='r3', arguments=n.McpReadResourceArgs(server='docs')), None, ctx=write_ctx))
