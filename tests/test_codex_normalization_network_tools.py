"""Codex web search/fetch, tool_search and image generation normalization."""
import base64
import json
import unittest
from unittest.mock import patch

from multiverse import normalized_transcript as n
from multiverse.harnesses.codex.normalization import calls, cells, display, media, network_tools, target
from multiverse.harnesses.codex.normalization.context import Context


def _make_target(*, tool_mode='direct', standalone_web=False, nested_search=False):
    return target.Target(
        model='gpt-6.1-terra', provider='openai', tool_mode=tool_mode,
        multi_agent_version='v1', agent_namespace='collaboration', nested_agents=False,
        async_namespace=None, nested_messages=False, nested_search=nested_search,
        standalone_web=standalone_web, direct_namespaces=frozenset(),
        direct_servers=frozenset(), direct_connectors=frozenset(), strict_third_party=False,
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
                blocks.append(media.inline_part(part.mime_type or 'image/png', part.data, detail=part.detail or 'high'))
    return blocks


class WebToolsTest(unittest.TestCase):
    def test_hosted_web_search_and_fetch_roundtrip_and_encryption(self):
        """Hosted web_search_call items are self-contained, guard encrypted_content, and follow target.standalone_web."""
        read_ctx = Context(cwd='/work', model='gpt-6.1-terra', provider='openai', account='acct-a')

        hosted_search = {
            'type': 'web_search_call', 'id': 'ws_1', 'status': 'completed',
            'encrypted_content': 'secret-web-blob',
            'action': {'type': 'search', 'query': 'codex release', 'queries': ['codex release', 'codex 0.177']},
        }
        disp_search = display.web_search('ws_1', hosted_search['action'], hosted=True)
        action = network_tools.read(hosted_search, None, disp_search, ctx=read_ctx)
        self.assertEqual(action.call.tool, 'web_search')
        self.assertEqual(action.call.call_id, 'ws_1')
        self.assertEqual(action.call.arguments.query, 'codex release')
        self.assertEqual(action.call.arguments.queries, ('codex release', 'codex 0.177'))
        self.assertIsNotNone(action.call.arguments.hosted_opaque)
        self.assertNotIn(b'ws_1', action.call.arguments.hosted_opaque.data)
        self.assertEqual(action.result.detail.outcome, 'missing')

        # Same account + hosted target restores encrypted_content and remaps id cleanly.
        remapped = n.ToolCall(call_id='ws_new', arguments=action.call.arguments)
        same_ctx = Context(cwd='/work', provider='openai', account='acct-a',
                           target=_make_target(standalone_web=False))
        native = network_tools.write(remapped, action.result, ctx=same_ctx)[0]
        self.assertEqual(same_ctx.lost, [])
        self.assertEqual(native.call, {**hosted_search, 'id': 'ws_new'})
        self.assertIsNone(native.output)
        self.assertEqual(native.item['type'], 'WebSearch')
        self.assertEqual(native.item['id'], 'ws_new')

        # Mismatched account drops encrypted_content and never leaks it.
        other_ctx = Context(cwd='/work', provider='openai', account='acct-b',
                            target=_make_target(standalone_web=False))
        other = network_tools.write(remapped, action.result, ctx=other_ctx)[0]
        self.assertNotIn('encrypted_content', other.call)
        self.assertNotIn('secret-web-blob', str(other))
        self.assertEqual(len(other_ctx.lost), 1)

        # Standalone target converts hosted search to web.run with neutral lost-result text.
        standalone_ctx = Context(cwd='/work', provider='openai', account='acct-a',
                                 target=_make_target(standalone_web=True))
        converted = network_tools.write(remapped, action.result, ctx=standalone_ctx)[0]
        self.assertEqual(converted.call['namespace'], 'web')
        self.assertEqual(converted.call['name'], 'run')
        self.assertIn('lost in transcript', converted.output[0]['text'])
        self.assertTrue(standalone_ctx.lost)

        # Hosted open_page and find_in_page decode to web_fetch and restore only when hosted search is active.
        for cid, act, expected_url, expected_pattern in (
            ('ws_open', {'type': 'open_page', 'url': 'https://example.org'}, 'https://example.org', None),
            ('ws_find', {'type': 'find_in_page', 'url': 'https://example.org', 'pattern': 'install'},
             'https://example.org', 'install'),
        ):
            with self.subTest(cid=cid):
                raw_call = {'type': 'web_search_call', 'id': cid, 'status': 'completed', 'action': act}
                fetched = network_tools.read(raw_call, None, None, ctx=read_ctx)
                self.assertEqual(fetched.call.tool, 'web_fetch')
                self.assertEqual(fetched.call.arguments.url, expected_url)
                self.assertEqual(fetched.call.arguments.find_pattern, expected_pattern)
                self.assertEqual(fetched.result.detail.outcome, 'missing')

                restored = network_tools.write(fetched.call, fetched.result, ctx=same_ctx)[0]
                self.assertEqual(restored.call['action'], act)
                self.assertIsNone(restored.output)
                self.assertEqual(restored.item['type'], 'WebSearch')

                # Standalone-web target and foreign web_fetch without hosted_opaque fall back to foreign writer.
                self.assertIsNone(network_tools.write(fetched.call, fetched.result, ctx=standalone_ctx))
        foreign_fetch = n.ToolCall(call_id='wf1', arguments=n.WebFetchArgs(url='https://example.org', prompt='summarize'))
        self.assertIsNone(network_tools.write(foreign_fetch, None, ctx=same_ctx))

    def test_standalone_web_run_and_display_items(self):
        """Only search-only web.run maps to web_search; mixed commands fall back, and standalone items decode."""
        read_ctx = Context(cwd='/work', provider='openai', account='acct-a')
        search_args = {
            'search_query': [
                {'q': 'python typing', 'recency': 7, 'domains': ['docs.python.org']},
                {'q': 'python dataclasses', 'recency': 7, 'domains': ['docs.python.org']},
            ],
            'response_length': 'short',
        }
        call = calls.tool_call('run', search_args, 'wr1', namespace='web')
        out = calls.tool_output(call, [{'type': 'input_text', 'text': 'summary text'}])
        legacy_end = {
            'type': 'web_search_end', 'call_id': 'wr1', 'query': 'python typing ...',
            'action': {'type': 'search', 'queries': ['python typing', 'python dataclasses']},
            'results': [{'title': 'Python Docs', 'url': 'https://docs.python.org/3/'}],
        }
        action = network_tools.read(call, out, legacy_end, ctx=read_ctx)
        self.assertEqual(action.call.tool, 'web_search')
        self.assertEqual(action.call.arguments.queries, ('python typing', 'python dataclasses'))
        self.assertEqual(action.call.arguments.allowed_domains, ('docs.python.org',))
        self.assertEqual(action.call.arguments.recency, 7)
        self.assertEqual(action.call.arguments.response_length, 'short')
        self.assertEqual(action.result.detail.outcome, 'ok')
        self.assertEqual(action.result.detail.sources, (n.WebSource(url='https://docs.python.org/3/', title='Python Docs'),))
        self.assertEqual(action.result.content, (n.TextPart(text='summary text'),))

        # Paired unanswered web.run leaves result None.
        self.assertIsNone(network_tools.read(call, None, legacy_end, ctx=read_ctx).result)

        # Mixed or non-search web.run returns None for fallback to other_tool.
        for other_args in (
            {'search_query': [{'q': 'a'}], 'open': [{'ref_id': 'https://example.org'}]},
            {'open': [{'ref_id': 'https://example.org'}]},
            {'literature_search_query': [{'q': 'papers'}]},
            {'finance': [{'ticker': 'AAPL', 'type': 'equity'}]},
        ):
            other_call = calls.tool_call('run', other_args, 'wrx', namespace='web')
            self.assertIsNone(network_tools.read(other_call, None, None, ctx=read_ctx))

        # Standalone Extension(web.search) display items (from Code Mode) decode search/openPage/findInPage.
        ext_search = display.web_run('s1', {'search_query': [{'q': 'one'}, {'q': 'two'}]})
        self.assertEqual(network_tools.read(None, None, ext_search, ctx=read_ctx).call.arguments.queries, ('one', 'two'))
        ext_open = display.web_run('s2', {'open': [{'ref_id': 'https://example.org'}]})
        self.assertEqual(network_tools.read(None, None, ext_open, ctx=read_ctx).call.arguments.url, 'https://example.org')
        ext_find = display.web_run('s3', {'find': [{'ref_id': 'https://example.org', 'pattern': 'needle'}]})
        find_action = network_tools.read(None, None, ext_find, ctx=read_ctx)
        self.assertEqual((find_action.call.tool, find_action.call.arguments.find_pattern), ('web_fetch', 'needle'))

        # Writing web_search onto standalone_web + code_mode produces web.run + nested text + losses for blocked/mode.
        cm_ctx = Context(cwd='/work', target=_make_target(tool_mode='code_mode', standalone_web=True))
        foreign_search = n.ToolCall(
            call_id='ws_f',
            arguments=n.WebSearchArgs(
                query='rust', allowed_domains=('rust-lang.org',), blocked_domains=('spam.example',), mode='extended',
            ),
        )
        foreign_res = n.ToolResult(call_id='ws_f', detail=n.WebSearchDetail(outcome='ok'),
                                   content=(n.TextPart(text='rust results'),))
        native = network_tools.write(foreign_search, foreign_res, ctx=cm_ctx)[0]
        self.assertEqual(native.call['namespace'], 'web')
        self.assertEqual(native.nested, 'rust results')
        self.assertEqual(native.item['kind'], 'web.search')
        script, _ = cells.one_call(native.call, native.nested)
        self.assertIn('tools.web__run', script['input'])
        self.assertEqual(len(cm_ctx.lost), 2)

        # Without standalone_web, non-hosted web_search returns None (foreign pair).
        hosted_only_ctx = Context(cwd='/work', target=_make_target(standalone_web=False))
        self.assertIsNone(network_tools.write(foreign_search, foreign_res, ctx=hosted_only_ctx))

        # Raw web.run output containing any non-text block (inline image or file_id) stays direct with no false loss.
        for label, parts in (
            ('inline', (n.TextPart(text='caption'), n.ImagePart(mime_type='image/png', data=b'\x89PNG'))),
            ('file_id', (n.ImagePart(file_id='file_w1'),)),
        ):
            with self.subTest(raw_web=label):
                raw_web_ctx = Context(cwd='/work', target=_make_target(tool_mode='code_mode', standalone_web=True))
                raw_web_res = n.ToolResult(call_id='ws_f', detail=n.WebSearchDetail(outcome='raw'), content=parts)
                with patch.object(media, 'write_parts', _fake_write_parts, create=True):
                    raw_web_native = network_tools.write(
                        n.ToolCall(call_id='ws_f', arguments=n.WebSearchArgs(query='rust')),
                        raw_web_res, ctx=raw_web_ctx,
                    )[0]
                self.assertTrue(raw_web_native.direct)
                self.assertIsNone(raw_web_native.nested)
                self.assertEqual(raw_web_ctx.lost, [])

    def test_web_run_preserves_cited_sources_with_summary_without_dupes(self):
        """Writing web_search with both summary text and detail.sources must preserve cited URLs in wire and Code Mode outputs without duplicates."""
        call = n.ToolCall(call_id='ws_src', arguments=n.WebSearchArgs(query='rust 1.85'))
        sources = (
            n.WebSource(url='https://already.example/page', title='Already Cited'),
            n.WebSource(url='https://example.org/docs', title='Docs Root'),
            n.WebSource(url='https://new.example/a'),
            n.WebSource(url='https://new.example/a', title='Alpha\nNotes'),
        )
        summary = 'See https://already.example/page and https://example.org/docs/v2 for release notes.'
        res = n.ToolResult(
            call_id='ws_src',
            detail=n.WebSearchDetail(outcome='ok', sources=sources),
            content=(n.TextPart(text=summary),),
        )

        # Both direct and Code Mode carry summary + missing cited URLs, avoiding duplicates and prefix false-positives.
        for mode in ('direct', 'code_mode'):
            with self.subTest(mode=mode):
                ctx = Context(cwd='/work', target=_make_target(tool_mode=mode, standalone_web=True))
                native = network_tools.write(call, res, ctx=ctx)[0]
                wire_text = native.output[0]['text']
                self.assertTrue(wire_text.startswith(summary + '\n\nSources:\n'))
                self.assertEqual(wire_text.count('https://already.example/page'), 1)
                self.assertEqual(wire_text.count('https://example.org/docs/v2'), 1)
                self.assertIn('- Docs Root: https://example.org/docs', wire_text)
                self.assertEqual(wire_text.count('https://new.example/a'), 1)
                self.assertIn('- Alpha Notes: https://new.example/a', wire_text)
                if mode == 'code_mode':
                    self.assertEqual(native.nested, wire_text)
                    _, script_out = cells.one_call(native.call, native.nested)
                    self.assertEqual(script_out['output'][1]['text'], wire_text)
                else:
                    self.assertIsNone(native.nested)

                # Idempotence: reading the written web.run back and writing again adds no duplicates.
                reread = network_tools.read(
                    native.call, calls.tool_output(native.call, native.output), native.item,
                    ctx=Context(cwd='/work'),
                )
                rewritten = network_tools.write(reread.call, reread.result, ctx=ctx)[0]
                self.assertEqual(rewritten.output[0]['text'], wire_text)

        # When every cited URL is already in the summary, the summary stays unchanged with no extra Sources block.
        already_ctx = Context(cwd='/work', target=_make_target(tool_mode='direct', standalone_web=True))
        already_res = n.ToolResult(
            call_id='ws_src',
            detail=n.WebSearchDetail(outcome='ok', sources=(n.WebSource(url='https://already.example/page'),)),
            content=(n.TextPart(text='Details at [page](https://already.example/page).'),),
        )
        already_native = network_tools.write(call, already_res, ctx=already_ctx)[0]
        self.assertEqual(already_native.output[0]['text'], 'Details at [page](https://already.example/page).')

        # Empty summary with duplicate sources emits only the deduplicated bullet list.
        only_ctx = Context(cwd='/work', target=_make_target(tool_mode='direct', standalone_web=True))
        only_res = n.ToolResult(
            call_id='ws_src',
            detail=n.WebSearchDetail(outcome='ok', sources=(
                n.WebSource(url='https://a.example', title='A'),
                n.WebSource(url='https://a.example', title='A'),
            )),
            content=(),
        )
        only_native = network_tools.write(call, only_res, ctx=only_ctx)[0]
        self.assertEqual(only_native.output[0]['text'], '- A: https://a.example')


class ToolSearchTest(unittest.TestCase):
    def test_app_search_names_keep_app_and_tool_separate(self):
        """Two distinct app tools can have the same Code Mode spelling, but need different search references."""
        tools = [
            {'type': 'namespace', 'name': 'mcp__codex_apps__my_drive',
             'tools': [{'type': 'function', 'name': '_search'}, {'type': 'function', 'name': 'open'}]},
            {'type': 'namespace', 'name': 'mcp__codex_apps__my', 'tools': [{'name': '_drive_search'}]},
            {'type': 'namespace', 'name': 'codex_apps__my_drive', 'tools': [{'name': '_search'}]},
            {'type': 'namespace', 'name': 'mcp__ordinary', 'tools': [{'name': '_search'}]},
            {'type': 'function', 'name': 'mcp__codex_apps__my_drive_search'},
        ]
        call = {'type': 'tool_search_call', 'call_id': 's', 'execution': 'client', 'arguments': {'query': 'drive'}}
        action = network_tools.read(call, calls.tool_output(call, tools), None, ctx=Context(cwd='/work'))
        matches = action.result.detail.tools
        self.assertEqual([match.name for match in matches], [
            'mcp__codex_apps__my_drive__search', 'mcp__codex_apps__my_drive__open',
            'mcp__codex_apps__my__drive_search', 'codex_apps__my_drive__search',
            'mcp__ordinary_search', 'mcp__codex_apps__my_drive_search',
        ])
        self.assertEqual(matches[0].definition, {'type': 'function', 'name': '_search'})

    def test_tool_search_read_and_write_direct_and_code_mode(self):
        """tool_search flattens namespace specs on read and writes an empty tool list with lost names on Codex."""
        read_ctx = Context(cwd='/work', provider='openai', account='acct-a')
        call = {'type': 'tool_search_call', 'call_id': 'ts1', 'execution': 'client',
                'arguments': {'query': 'calendar', 'limit': 5}}
        output = {
            'type': 'tool_search_output', 'call_id': 'ts1', 'status': 'completed', 'execution': 'client',
            'tools': [
                {'type': 'function', 'name': 'standalone_fn', 'description': 'd'},
                {'type': 'namespace', 'name': 'mcp__calendar', 'description': 'ns',
                 'tools': [{'type': 'function', 'name': 'create_event', 'description': 'e'}]},
            ],
        }
        action = network_tools.read(call, output, None, ctx=read_ctx)
        self.assertEqual(action.call.tool, 'tool_search')
        self.assertEqual((action.call.arguments.query, action.call.arguments.limit), ('calendar', 5))
        self.assertEqual([m.name for m in action.result.detail.tools],
                         ['standalone_fn', 'mcp__calendar__create_event'])
        self.assertIsNotNone(action.result.detail.tools[1].definition)

        # Unanswered tool_search leaves result None.
        self.assertIsNone(network_tools.read(call, None, None, ctx=read_ctx).result)

        # Code Mode function_call tool_search reads JSON {"tools": [...]} and errors.
        cm_call = calls.tool_call('tool_search', {'query': 'drive'}, 'ts2')
        cm_out = calls.tool_output(cm_call, json.dumps({'tools': [{'name': 'mcp__drive__get', 'description': 'get'}]}))
        cm_action = network_tools.read(cm_call, cm_out, None, ctx=read_ctx)
        self.assertEqual([m.name for m in cm_action.result.detail.tools], ['mcp__drive__get'])
        err_action = network_tools.read(cm_call, calls.tool_output(cm_call, 'query must not be empty'), None, ctx=read_ctx)
        self.assertEqual(err_action.result.detail.outcome, 'error')
        raw_action = network_tools.read(cm_call, calls.tool_output(cm_call, 'not json'), None, ctx=read_ctx)
        self.assertEqual(raw_action.result.detail.outcome, 'raw')

        # Server-side tool_search_call with id instead of call_id.
        srv_call = {'type': 'tool_search_call', 'id': 'tsc_srv', 'execution': 'server', 'arguments': {'paths': ['crm']}}
        srv_out = {'type': 'tool_search_output', 'call_id': None, 'status': 'completed', 'execution': 'server', 'tools': []}
        srv_action = network_tools.read(srv_call, srv_out, None, ctx=read_ctx)
        self.assertEqual(srv_action.call.call_id, 'tsc_srv')
        self.assertEqual(srv_action.result.detail.tools, ())

        # Direct write emits tool_search_call + empty tools list and records matched names in lost.
        direct_ctx = Context(cwd='/work', target=_make_target(tool_mode='direct'))
        native = network_tools.write(action.call, action.result, ctx=direct_ctx)[0]
        self.assertEqual(native.call, {'type': 'tool_search_call', 'call_id': 'ts1', 'execution': 'client',
                                       'arguments': {'query': 'calendar', 'limit': 5}})
        self.assertEqual(native.output, [])
        self.assertIsNone(native.nested)
        self.assertIsNone(native.item)
        self.assertEqual(calls.tool_output(native.call, native.output)['tools'], [])
        self.assertEqual(len(direct_ctx.lost), 1)
        self.assertIn('mcp__calendar__create_event', direct_ctx.lost[0])

        # Code Mode with nested_search provides {"tools": []} for cells.one_call.
        nested_ctx = Context(cwd='/work', target=_make_target(tool_mode='code_mode', nested_search=True))
        nested_native = network_tools.write(action.call, action.result, ctx=nested_ctx)[0]
        self.assertEqual(nested_native.nested, {'tools': []})
        script, _ = cells.one_call(nested_native.call, nested_native.nested)
        self.assertIn('tools.tool_search', script['input'])


class GenerateImageTest(unittest.TestCase):
    def test_hosted_image_generation_roundtrip_and_encryption(self):
        """Hosted image_generation_call is self-contained, sniffs GIF/PNG, and guards encrypted_content."""
        read_ctx = Context(cwd='/work', provider='openai', account='acct-a')
        gif_bytes = b'GIF89a\x01\x00\x01\x00'
        gif_b64 = base64.b64encode(gif_bytes).decode()
        hosted = {
            'type': 'image_generation_call', 'id': 'ig_1', 'status': 'completed',
            'revised_prompt': 'an animated cat', 'result': gif_b64, 'encrypted_content': 'enc-img',
        }
        disp = display.image_generation('ig_1', status='completed', result=gif_b64, hosted=True,
                                        revised_prompt='an animated cat', saved_path='/work/cat.gif')
        action = network_tools.read(hosted, None, disp, ctx=read_ctx)
        self.assertEqual(action.call.tool, 'generate_image')
        self.assertEqual(action.call.call_id, 'ig_1')
        self.assertIsNotNone(action.call.arguments.hosted_opaque)
        # Image bytes are stored once in content, never duplicated in hosted_opaque.
        self.assertNotIn(gif_b64.encode(), action.call.arguments.hosted_opaque.data)
        self.assertEqual(action.result.detail.revised_prompt, 'an animated cat')
        self.assertEqual(action.result.detail.saved_paths, ('/work/cat.gif',))
        self.assertEqual(action.result.content[0].mime_type, 'image/gif')
        self.assertEqual(action.result.content[0].data, gif_bytes)

        same_ctx = Context(cwd='/work', provider='openai', account='acct-a', target=_make_target())
        native = network_tools.write(n.ToolCall(call_id='ig_2', arguments=action.call.arguments),
                                     action.result, ctx=same_ctx)[0]
        self.assertEqual(same_ctx.lost, [])
        self.assertEqual(native.call, {**hosted, 'id': 'ig_2'})
        self.assertIsNone(native.output)
        self.assertEqual(native.item['type'], 'ImageGeneration')
        self.assertEqual(native.item['saved_path'], '/work/cat.gif')

        other_ctx = Context(cwd='/work', provider='openai', account='acct-b', target=_make_target())
        other = network_tools.write(n.ToolCall(call_id='ig_3', arguments=action.call.arguments),
                                    action.result, ctx=other_ctx)[0]
        self.assertNotIn('encrypted_content', other.call)
        self.assertNotIn('enc-img', str(other))
        self.assertEqual(len(other_ctx.lost), 1)

    def test_extension_imagegen_read_write_and_legacy_display(self):
        """image_gen.imagegen handles qualified paths, fileId legacy items, Code Mode generatedImage(), and losses."""
        read_ctx = Context(cwd='/work', provider='openai', account='acct-a')
        png_bytes = b'\x89PNG\r\n\x1a\n'
        png_b64 = base64.b64encode(png_bytes).decode()
        img_args = {
            'prompt': 'blue cube',
            'gif': {'fps': 8},
            'transparent_background': True,
            'referenced_image_paths': [{'environment_id': 'env1', 'path': '/work/ref.png'}],
            'num_last_images_to_include': 1,
        }
        call = calls.tool_call('imagegen', img_args, 'im1', namespace='image_gen')
        hint = 'Generated images are saved to /work/out as /work/out/im1.png by default.'
        out = calls.tool_output(call, [
            {'type': 'input_image', 'image_url': f'data:image/png;base64,{png_b64}', 'detail': 'high'},
            {'type': 'input_text', 'text': hint},
        ])
        legacy_end = {
            'type': 'image_generation_end', 'call_id': 'im1', 'status': 'completed',
            'revised_prompt': 'blue cube', 'fileId': 'file_99', 'result': '',
            'transparent_background': True, 'saved_path': '/work/out/im1.png',
            'generation_id': 'gen_1',
        }
        with patch.object(media, 'read_parts', _fake_read_parts, create=True):
            action = network_tools.read(call, out, legacy_end, ctx=read_ctx)
        self.assertEqual(action.call.tool, 'generate_image')
        self.assertEqual(action.call.arguments.prompt, 'blue cube')
        self.assertEqual(action.call.arguments.animated, True)
        self.assertEqual(action.call.arguments.transparent_background, True)
        self.assertEqual(action.call.arguments.reference_image_paths, ('/work/ref.png',))
        self.assertEqual(action.call.arguments.include_recent_images, 1)
        self.assertEqual(action.result.detail.hint, hint)
        self.assertEqual(action.result.detail.saved_paths, ('/work/out/im1.png',))
        self.assertEqual(action.result.content[0].data, png_bytes)

        # Standalone legacy display item keeps fileId over empty result.
        standalone = network_tools.read(None, None, legacy_end, ctx=read_ctx)
        self.assertEqual(standalone.call.call_id, 'im1')
        self.assertEqual(standalone.result.content, (n.ImagePart(file_id='file_99', path='/work/out/im1.png'),))

        # Paired unanswered call leaves result None.
        self.assertIsNone(network_tools.read(call, None, legacy_end, ctx=read_ctx).result)

        # Error and raw outputs.
        err_action = network_tools.read(call, calls.tool_output(call, 'image generation failed: quota'), None, ctx=read_ctx)
        self.assertEqual(err_action.result.detail.outcome, 'error')
        raw_action = network_tools.read(call, calls.tool_output(call, 'unexpected text'), None, ctx=read_ctx)
        self.assertEqual(raw_action.result.detail.outcome, 'raw')

        # Write round-trip under Code Mode produces generatedImage() compatible nested dict and preserves extras.
        cm_ctx = Context(cwd='/work', provider='openai', account='acct-a', target=_make_target(tool_mode='code_mode'))
        with patch.object(media, 'write_parts', _fake_write_parts, create=True):
            native = network_tools.write(action.call, action.result, ctx=cm_ctx)[0]
        self.assertEqual(cm_ctx.lost, [])
        self.assertEqual(json.loads(native.call['arguments']), img_args)
        self.assertEqual(native.nested['output_hint'], hint)
        self.assertEqual(native.item['kind'], 'image_gen.generation')
        self.assertEqual(native.item['generationId'], 'gen_1')
        script, script_out = cells.one_call(native.call, native.nested)
        self.assertTrue(script['input'].startswith('generatedImage(await tools.image_gen__imagegen('))
        self.assertEqual(script_out['output'][1]['type'], 'input_image')

        # Antigravity generate_image records losses for unsupported name and aspect_ratio.
        ag_ctx = Context(cwd='/work', target=_make_target(tool_mode='direct'))
        ag_call = n.ToolCall(call_id='ag1', arguments=n.GenerateImageArgs(
            prompt='sunset', name='hero', aspect_ratio='16:9',
        ))
        ag_res = n.ToolResult(call_id='ag1', detail=n.GenerateImageDetail(outcome='ok', saved_paths=('/work/hero.png',)),
                              content=(n.ImagePart(mime_type='image/png', data=png_bytes),))
        with patch.object(media, 'write_parts', _fake_write_parts, create=True):
            ag_native = network_tools.write(ag_call, ag_res, ctx=ag_ctx)[0]
        self.assertEqual(ag_native.call['namespace'], 'image_gen')
        self.assertEqual(ag_native.item['result'], png_b64)
        self.assertEqual(len(ag_ctx.lost), 2)

        # Missing prompt without hosted_opaque returns None.
        self.assertIsNone(network_tools.write(n.ToolCall(call_id='no_p', arguments=n.GenerateImageArgs()), None, ctx=ag_ctx))

        # file_id-only image_gen.imagegen under Code Mode stays direct (nested=None) with no false loss.
        fid_ctx = Context(cwd='/work', target=_make_target(tool_mode='code_mode'))
        fid_call = n.ToolCall(call_id='fid1', arguments=n.GenerateImageArgs(prompt='sky'))
        fid_res = n.ToolResult(
            call_id='fid1', detail=n.GenerateImageDetail(outcome='ok', saved_paths=('/work/sky.png',), hint='saved'),
            content=(n.ImagePart(file_id='file_sky', path='/work/sky.png'),),
        )
        with patch.object(media, 'write_parts', _fake_write_parts, create=True):
            fid_native = network_tools.write(fid_call, fid_res, ctx=fid_ctx)[0]
        self.assertEqual(fid_native.item['fileId'], 'file_sky')
        self.assertEqual(fid_ctx.lost, [])
        self.assertIsNone(fid_native.nested)
        self.assertEqual(fid_native.output[0], {'type': 'input_image', 'file_id': 'file_sky'})

        # Raw image_gen.imagegen with any non-text block (inline image or file_id) returns direct=True, nested=None, no loss.
        for label, parts in (
            ('inline', (n.TextPart(text='raw note'), n.ImagePart(mime_type='image/png', data=png_bytes))),
            ('file_id', (n.ImagePart(file_id='file_raw'),)),
        ):
            with self.subTest(raw_image=label):
                raw_img_ctx = Context(cwd='/work', target=_make_target(tool_mode='code_mode'))
                raw_img_res = n.ToolResult(call_id='fid1', detail=n.GenerateImageDetail(outcome='raw'), content=parts)
                with patch.object(media, 'write_parts', _fake_write_parts, create=True):
                    raw_img_native = network_tools.write(fid_call, raw_img_res, ctx=raw_img_ctx)[0]
                self.assertTrue(raw_img_native.direct)
                self.assertIsNone(raw_img_native.nested)
                self.assertEqual(raw_img_ctx.lost, [])
