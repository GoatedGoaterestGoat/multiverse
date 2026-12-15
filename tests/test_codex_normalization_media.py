"""Codex prompt attachment boundaries and media part preparation."""
import builtins
import io
import struct
import unittest
from unittest.mock import patch
import zlib

from multiverse import normalized_transcript as n
from multiverse.harnesses.codex.normalization import media, messages, target
from multiverse.harnesses.codex.normalization.context import Context


def text(value):
    return {'type': 'input_text', 'text': value}


def _png_chunk(tag, payload):
    crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
    return struct.pack('>I', len(payload)) + tag + payload + struct.pack('>I', crc)


def _minimal_png(width, height):
    ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    raw = b'\x00' + b'\x00\x00\x00' * width if width * height <= 16 else b'\x00'
    return (b'\x89PNG\r\n\x1a\n' + _png_chunk(b'IHDR', ihdr)
            + _png_chunk(b'IDAT', zlib.compress(raw)) + _png_chunk(b'IEND', b''))


def _minimal_gif(width, height):
    return b'GIF89a' + struct.pack('<HHBBB', width, height, 0x80, 0, 0) + b'\x00' * 6 + b'\x3b'


def _minimal_jpeg_header(width, height):
    sof0 = struct.pack('>BHHB', 8, height, width, 3) + b'\x01\x11\x00\x02\x11\x00\x03\x11\x00'
    return b'\xff\xd8\xff\xc0' + struct.pack('>H', len(sof0) + 2) + sof0 + b'\xff\xd9'


def _minimal_webp_vp8x(width, height):
    body = b'\x00' * 4 + (width - 1).to_bytes(3, 'little') + (height - 1).to_bytes(3, 'little')
    riff_body = b'WEBP' + b'VP8X' + struct.pack('<I', len(body)) + body
    return b'RIFF' + struct.pack('<I', len(riff_body)) + riff_body


def _write_ctx(model='gpt-6.3-astra', *, account='acct-1', provider='openai', source_harness='codex'):
    resolved = target.resolve(model=model)
    return Context(cwd='/work', model=model, account=account, provider=provider, target=resolved,
                   source_harness=source_harness)


class MediaTests(unittest.TestCase):
    def test_labels_are_positional_and_preserve_native_indices(self):
        """Inline and local media share numbering by type, with separate model and UI representations."""
        image = media.inline_part('image/png', b'\x89PNG', detail='high')
        audio = media.inline_part('audio/wav', b'RIFF')
        raw = [(text(' left '), None), (image, None), (audio, '/test/in.wav'),
               (text(' middle '), None), (image, '/test/a "b".png'), (text(' right '), None)]
        content = media.prompt_content(raw)
        self.assertEqual(content[2], text('<audio name=[Audio #1] path="/test/in.wav">'))
        self.assertEqual(content[6], text('<image name=[Image #2] path="/test/a "b".png">'))
        indexed = list(media.prompt_parts(content))
        self.assertEqual([i for i, _, _ in indexed], [0, 1, 3, 5, 7, 9])
        self.assertEqual([(part, path) for _, part, path in indexed], raw)
        payload = messages.message('user', content)
        kinds = [kind for _, kind, _ in messages.annotated_parts(payload)]
        self.assertEqual([kinds[i] for i, _, _ in indexed],
                         ['user.text', 'user.image', 'user.audio', 'user.text', 'user.image', 'user.text'])
        ui = messages.message_item(payload, item_id='ui')['content']
        self.assertEqual(ui[1], {'type': 'image', 'image_url': 'data:image/png;base64,iVBORw==', 'detail': 'high'})
        self.assertEqual(ui[2], {'type': 'local_audio', 'path': '/test/in.wav'})
        self.assertEqual(ui[4], {'type': 'local_image', 'path': '/test/a "b".png', 'detail': 'high'})

    def test_unmatched_markers_stay_text(self):
        """A literal label or a label for another medium must survive the reader."""
        image = {'type': 'input_image', 'file_id': 'file_1'}
        content = [text('<image>'), text('literal'), text('</image>'), text('<audio>'), image,
                   text('</audio>'), text(' <image>'), image, text('<image>'), image, text('</image>')]
        self.assertEqual([part for _, part, _ in media.prompt_parts(content)], content[:8] + [image])
        self.assertIsNone(media.inline_data(image))

    def test_data_is_self_contained(self):
        """Binary payloads round-trip exactly and malformed data never triggers external reads."""
        data = bytes(range(256))
        for mime in ('image/jpeg', 'image/webp', 'audio/mp4', 'audio/ogg'):
            self.assertEqual(media.inline_data(media.inline_part(mime, data)), (mime, data))
        self.assertEqual(media.inline_data({'type': 'input_audio', 'audio_url': 'DATA:audio/wav;BASE64,AAE='}),
                         ('audio/wav', b'\x00\x01'))
        for url in ('file:///test.png', 'https://invalid/test', 'data:image/png,AAE=', 'data:image/png;base64,!!!'):
            with self.assertRaises(ValueError):
                media.inline_data({'type': 'input_image', 'image_url': url})
        with self.assertRaises(ValueError):
            media.inline_part('application/pdf', b'%PDF')
        with patch.object(media, 'AUDIO_LIMIT', 2):
            with self.assertRaises(ValueError):
                media.inline_part('audio/wav', b'abc')
        self.assertIn('/source/input.pdf', media.omission_text('application/pdf', path='/source/input.pdf'))

    def test_image_patch_budget(self):
        """The 32-pixel patch cap can force a further shrink after the long-edge limit."""
        self.assertEqual(media.image_dimensions(2048, 2048), (1600, 1600))
        self.assertEqual(media.image_dimensions(6401, 100, original=True), (6000, 94))
        self.assertEqual(media.image_dimensions(6000, 6000, original=True), (3200, 3200))
        self.assertEqual(media.image_dimensions(18, 4096), (9, 2048))
        self.assertEqual(media.image_dimensions(1, 4097), (1, 2048))
        self.assertEqual(media.image_dimensions(500, 720), (500, 720))

    def test_header_probe_handles_supported_formats_and_corrupt_bytes(self):
        """Pure-Python header probing gates pass-through without requiring Pillow."""
        self.assertEqual(media.probe_image(_minimal_png(64, 32)), ('image/png', 64, 32))
        self.assertEqual(media.probe_image(_minimal_gif(12, 8)), ('image/gif', 12, 8))
        self.assertEqual(media.probe_image(_minimal_jpeg_header(320, 240)), ('image/jpeg', 320, 240))
        self.assertEqual(media.probe_image(_minimal_webp_vp8x(400, 300)), ('image/webp', 400, 300))
        self.assertIsNone(media.probe_image(b'not-an-image'))
        self.assertIsNone(media.probe_image(b'\xff\xd8\xff\xc0\x00\x02'))

    def test_read_and_write_parts_cover_tool_outputs_audio_gating_and_opaque_isolation(self):
        """Tool outputs and prompts share typed part codecs with model-capability and provenance gates."""
        png = _minimal_png(4, 4)
        read_ctx = Context(cwd='/work', model='gpt-6.3-astra', account='acct-1', provider='openai')
        native_blocks = [
            text('before'),
            text('<image name=[Image #1] path="/work/img.png">'),
            media.inline_part('image/png', png, detail='high'),
            text('</image>'),
            {'type': 'input_image', 'file_id': 'file_img_1'},
            media.inline_part('audio/wav', b'RIFFdata'),
            {'type': 'input_audio', 'file_id': 'file_aud_1'},
            {'type': 'encrypted_content', 'encrypted_content': 'secret-ciphertext'},
        ]
        parts = media.read_parts(native_blocks, ctx=read_ctx)
        self.assertEqual(read_ctx.lost, [])
        self.assertEqual(parts[0], n.TextPart(text='before'))
        self.assertEqual(parts[1], n.ImagePart(mime_type='image/png', data=png, path='/work/img.png',
                                               detail='high', size_bytes=len(png)))
        self.assertEqual(parts[2], n.ImagePart(file_id='file_img_1'))
        self.assertEqual(parts[3], n.AudioPart(mime_type='audio/wav', data=b'RIFFdata', size_bytes=8))
        self.assertEqual(parts[4], n.AudioPart(file_id='file_aud_1'))
        self.assertIsInstance(parts[5], n.OpaquePayload)

        # Same account/provider on audio-capable model preserves everything including encrypted_content.
        astra_ctx = _write_ctx('gpt-6.3-astra', account='acct-1', provider='openai')
        written = media.write_parts(parts, ctx=astra_ctx)
        self.assertEqual(astra_ctx.lost, [])
        self.assertEqual(written[0], text('before'))
        self.assertEqual(written[1]['type'], 'input_image')
        self.assertEqual(written[2], {'type': 'input_image', 'file_id': 'file_img_1'})
        self.assertEqual(written[3]['type'], 'input_audio')
        self.assertEqual(written[4], {'type': 'input_audio', 'file_id': 'file_aud_1'})
        self.assertEqual(written[5], {'type': 'encrypted_content', 'encrypted_content': 'secret-ciphertext'})

        # Non-audio model + mismatched account omits audio and never leaks ciphertext.
        terra_ctx = _write_ctx('gpt-6.1-terra', account='acct-2', provider='openai')
        written_other = media.write_parts(parts, ctx=terra_ctx)
        self.assertTrue(any('audio' in item.lower() for item in terra_ctx.lost))
        self.assertTrue(any('encrypted' in item.lower() for item in terra_ctx.lost))
        self.assertNotIn('secret-ciphertext', str(written_other))
        self.assertEqual(written_other[3]['type'], 'input_text')
        self.assertEqual(written_other[5]['type'], 'input_text')

    def test_write_parts_audio_aliases_files_resources_and_assistant_media_omission(self):
        """Audio aliases canonicalize, PDFs and assistant media omit with path and loss, resources serialize."""
        ctx = _write_ctx('gpt-6.3-astra')
        parts = (
            n.AudioPart(mime_type='audio/x-wav', data=b'RIFF1'),
            n.AudioPart(mime_type='audio/mp3', data=b'ID3'),
            n.AudioPart(mime_type='audio/m4a', data=b'ftyp'),
            n.AudioPart(mime_type='audio/flac', data=b'fLaC', path='/work/clip.flac'),
            n.FilePart(mime_type='application/pdf', data=b'%PDF', path='/work/doc.pdf'),
            n.ImagePart(mime_type='image/png', data=_minimal_png(2, 2), detail='low'),
            n.ImagePart(mime_type='image/png', data=_minimal_png(2, 2), detail='ultra'),
            n.ResourcePart(uri='file:///a.txt', mime_type='text/plain', text='hello'),
            n.ResourceLinkPart(uri='file:///b.txt', name='b'),
        )
        blocks = media.write_parts(parts, ctx=ctx)
        self.assertTrue(blocks[0]['audio_url'].startswith('data:audio/wav;base64,'))
        self.assertTrue(blocks[1]['audio_url'].startswith('data:audio/mpeg;base64,'))
        self.assertTrue(blocks[2]['audio_url'].startswith('data:audio/mp4;base64,'))
        self.assertIn('/work/clip.flac', blocks[3]['text'])
        self.assertIn('/work/doc.pdf', blocks[4]['text'])
        self.assertEqual(blocks[5]['detail'], 'low')
        self.assertNotIn('detail', blocks[6])
        self.assertIn('"type":"resource"', blocks[7]['text'])
        self.assertIn('"type":"resource_link"', blocks[8]['text'])
        self.assertEqual(len(ctx.lost), 3)

        assistant_ctx = _write_ctx('gpt-6.3-astra')
        assistant_blocks = media.write_parts(
            (n.ImagePart(mime_type='image/png', data=_minimal_png(2, 2), path='/work/out.png'),),
            ctx=assistant_ctx, allow_media=False,
        )
        self.assertEqual(assistant_blocks[0]['type'], 'input_text')
        self.assertIn('/work/out.png', assistant_blocks[0]['text'])
        self.assertEqual(len(assistant_ctx.lost), 1)

    def test_missing_pillow_fallback_preserves_in_bounds_and_omits_oversized_or_gif_with_loss(self):
        """Without Pillow, in-bounds PNG passes through intact while oversized images and GIFs omit cleanly."""
        small = _minimal_png(16, 16)
        huge = _minimal_png(3000, 3000)
        gif = _minimal_gif(16, 16)
        real_import = builtins.__import__

        def block_pil(name, *args, **kwargs):
            if name == 'PIL' or name.startswith('PIL.'):
                raise ImportError('Pillow blocked by test')
            return real_import(name, *args, **kwargs)

        with patch.object(builtins, '__import__', side_effect=block_pil):
            ctx = _write_ctx('gpt-6.1-terra')
            blocks = media.write_parts((
                n.ImagePart(mime_type='image/png', data=small),
                n.ImagePart(mime_type='image/png', data=huge, path='/work/huge.png'),
                n.ImagePart(mime_type='image/gif', data=gif, path='/work/anim.gif'),
            ), ctx=ctx)
        self.assertEqual(blocks[0]['type'], 'input_image')
        self.assertEqual(media.inline_data(blocks[0]), ('image/png', small))
        self.assertEqual(blocks[1]['type'], 'input_text')
        self.assertIn('/work/huge.png', blocks[1]['text'])
        self.assertEqual(blocks[2]['type'], 'input_text')
        self.assertIn('/work/anim.gif', blocks[2]['text'])
        self.assertEqual(len(ctx.lost), 2)
        self.assertTrue(all('Pillow' in item for item in ctx.lost))

    def test_pillow_resizes_oversized_images_and_converts_animated_gif(self):
        """When Pillow is available, oversized images shrink to Codex limits and GIFs convert to static PNG."""
        try:
            from PIL import Image as image_mod
        except ImportError:
            self.skipTest('Pillow is not installed in this Python environment')

        buf = io.BytesIO()
        image_mod.new('RGB', (2048, 2048), (10, 20, 30)).save(buf, format='PNG')
        oversized_png = buf.getvalue()

        gif_buf = io.BytesIO()
        frame1 = image_mod.new('RGB', (20, 10), (255, 0, 0))
        frame2 = image_mod.new('RGB', (20, 10), (0, 255, 0))
        frame1.save(gif_buf, format='GIF', save_all=True, append_images=[frame2])
        animated_gif = gif_buf.getvalue()

        ctx = _write_ctx('gpt-6.1-terra')
        blocks = media.write_parts((
            n.ImagePart(mime_type='image/png', data=oversized_png, path='/work/big.png'),
            n.ImagePart(mime_type='image/png', data=oversized_png, detail='original'),
            n.ImagePart(mime_type='image/gif', data=animated_gif, path='/work/loop.gif'),
        ), ctx=ctx)
        mime0, out0 = media.inline_data(blocks[0])
        self.assertEqual(media.probe_image(out0), ('image/png', 1600, 1600))
        self.assertEqual(mime0, 'image/png')
        # Original detail allows up to 6000x6000 / 10000 patches, so 2048x2048 passes through untouched.
        self.assertEqual(media.inline_data(blocks[1]), ('image/png', oversized_png))
        mime2, out2 = media.inline_data(blocks[2])
        self.assertEqual(mime2, 'image/png')
        self.assertEqual(media.probe_image(out2), ('image/png', 20, 10))
        self.assertTrue(any('1600x1600' in item and '/work/big.png' in item for item in ctx.lost))
        self.assertTrue(any('animated' in item.lower() and '/work/loop.gif' in item for item in ctx.lost))

        # Verify JPEG and WebP (VP8 & VP8L) header probing and oversized JPEG shrinking.
        jpeg_buf = io.BytesIO()
        image_mod.new('RGB', (3000, 1500), (40, 50, 60)).save(jpeg_buf, format='JPEG')
        webp_lossy_buf = io.BytesIO()
        image_mod.new('RGB', (64, 48), (1, 2, 3)).save(webp_lossy_buf, format='WEBP', lossless=False)
        webp_lossless_buf = io.BytesIO()
        image_mod.new('RGBA', (32, 24), (1, 2, 3, 255)).save(webp_lossless_buf, format='WEBP', lossless=True)
        self.assertEqual(media.probe_image(jpeg_buf.getvalue()), ('image/jpeg', 3000, 1500))
        self.assertEqual(media.probe_image(webp_lossy_buf.getvalue()), ('image/webp', 64, 48))
        self.assertEqual(media.probe_image(webp_lossless_buf.getvalue()), ('image/webp', 32, 24))

        jpeg_ctx = _write_ctx('gpt-6.1-terra')
        jpeg_blocks = media.write_parts((
            n.ImagePart(mime_type='image/jpeg', data=jpeg_buf.getvalue(), path='/work/wide.jpg'),
            n.ImagePart(mime_type='image/png', data=b'corrupt-bytes', path='/work/bad.png'),
        ), ctx=jpeg_ctx)
        jmime, jout = media.inline_data(jpeg_blocks[0])
        self.assertEqual(jmime, 'image/jpeg')
        self.assertEqual(media.probe_image(jout), ('image/jpeg', 2048, 1024))
        self.assertEqual(jpeg_blocks[1]['type'], 'input_text')
        self.assertIn('/work/bad.png', jpeg_blocks[1]['text'])
        self.assertEqual(len(jpeg_ctx.lost), 2)

    def test_split_inline_image_markers_places_matched_images_and_keeps_unmatched_literal(self):
        """Matched [Image #N] markers split text at the pasted position without duplicating or dropping unmatched markers."""
        png1 = _minimal_png(2, 2)
        png2 = _minimal_png(3, 3)
        content = [
            text('<image name=[Image #1] path="/work/a.png">'),
            media.inline_part('image/png', png1),
            text('</image>'),
            text('<image name=[Image #2] path="/work/b.png">'),
            media.inline_part('image/png', png2),
            text('</image>'),
            text('Compare [Image #1] with [Image #2] and [Image #3]'),
        ]
        ctx = Context(cwd='/work')
        parts = media.read_parts(content, ctx=ctx, split_markers=True)
        self.assertEqual(parts, (
            n.TextPart(text='Compare '),
            n.ImagePart(mime_type='image/png', data=png1, path='/work/a.png', size_bytes=len(png1)),
            n.TextPart(text=' with '),
            n.ImagePart(mime_type='image/png', data=png2, path='/work/b.png', size_bytes=len(png2)),
            n.TextPart(text=' and [Image #3]'),
        ))

    def test_foreign_media_file_id_omitted_while_codex_retained(self):
        """Non-Codex or unknown-provenance file_id handles must never be emitted as Codex file_ids."""
        parts = (
            n.ImagePart(file_id='media-img-42', mime_type='image/png', path='/work/a.png'),
            n.AudioPart(file_id='media-aud-99', mime_type='audio/wav', path='/work/b.wav'),
        )
        for harness in ('agy', 'claude', None):
            with self.subTest(source_harness=harness):
                ctx = _write_ctx('gpt-6.3-astra', source_harness=harness)
                blocks = media.write_parts(parts, ctx=ctx)
                self.assertEqual([b['type'] for b in blocks], ['input_text', 'input_text'])
                self.assertNotIn('media-img-42', str(blocks))
                self.assertNotIn('media-aud-99', str(blocks))
                self.assertIn('/work/a.png', blocks[0]['text'])
                self.assertIn('/work/b.wav', blocks[1]['text'])
                self.assertEqual(len(ctx.lost), 2)
        codex_ctx = _write_ctx('gpt-6.3-astra', source_harness='codex')
        codex_blocks = media.write_parts(parts, ctx=codex_ctx)
        self.assertEqual(codex_ctx.lost, [])
        self.assertEqual(codex_blocks, [
            {'type': 'input_image', 'file_id': 'media-img-42'},
            {'type': 'input_audio', 'file_id': 'media-aud-99'},
        ])

    def test_prepare_image_reencoding_loss_gating_and_unchanged_control(self):
        """Same-dimension re-encoding reports one loss without duplicating resize/animation losses or flagging unchanged bytes."""
        png = _minimal_png(16, 16)
        unchanged_lost = []
        self.assertEqual(
            media.prepare_image(png, 'image/png', path='/work/same.png', lost=unchanged_lost),
            ('image/png', png, None),
        )
        self.assertEqual(unchanged_lost, [])

        bmp_stub = b'BM\x00\x00fake-bmp'
        reencoded_result = n.ImageFitResult(
            ok=True, data=b'\xff\xd8\xff\xe0reencoded-jpeg', mime_type='image/jpeg',
            width=32, height=24, original_width=32, original_height=24,
            changed=True, animated=False,
        )
        with patch.object(n, 'fit_image', return_value=reencoded_result):
            reencoded_lost = []
            prepared = media.prepare_image(bmp_stub, 'image/bmp', path='/work/shot.bmp', lost=reencoded_lost)
        self.assertEqual(prepared, ('image/jpeg', reencoded_result.data, None))
        self.assertEqual(len(reencoded_lost), 1)
        self.assertIn('Re-encoded image (/work/shot.bmp) as image/jpeg', reencoded_lost[0])

        # Identical bytes never emit a re-encoding loss even if changed=True.
        same_bytes_result = n.ImageFitResult(
            ok=True, data=png, mime_type='image/png',
            width=16, height=16, original_width=16, original_height=16,
            changed=True, animated=False,
        )
        with patch.object(n, 'fit_image', return_value=same_bytes_result):
            same_bytes_lost = []
            media.prepare_image(png, 'image/png', path='/work/same.png', lost=same_bytes_lost)
        self.assertEqual(same_bytes_lost, [])

        # Resize and animation flattening already report their own losses without adding a duplicate re-encode loss.
        resized_result = n.ImageFitResult(
            ok=True, data=b'\xff\xd8\xff\xe0smaller', mime_type='image/jpeg',
            width=1600, height=1600, original_width=2048, original_height=2048,
            changed=True, animated=False,
        )
        with patch.object(n, 'fit_image', return_value=resized_result):
            resized_lost = []
            media.prepare_image(bmp_stub, 'image/bmp', path='/work/big.bmp', lost=resized_lost)
        self.assertEqual(len(resized_lost), 1)
        self.assertIn('Resized image', resized_lost[0])

        animated_result = n.ImageFitResult(
            ok=True, data=b'\x89PNGstatic', mime_type='image/png',
            width=20, height=10, original_width=20, original_height=10,
            changed=True, animated=True,
        )
        with patch.object(n, 'fit_image', return_value=animated_result):
            animated_lost = []
            media.prepare_image(b'GIF89a...', 'image/gif', path='/work/anim.gif', lost=animated_lost)
        self.assertEqual(len(animated_lost), 1)
        self.assertIn('Converted animated image', animated_lost[0])

    def test_pillow_same_dimension_reencoding_reports_loss_once_with_unchanged_control(self):
        """With Pillow, BMP->JPEG and static GIF->PNG report one re-encoding loss while unchanged PNG/JPEG report none."""
        try:
            from PIL import Image as image_mod
        except ImportError:
            self.skipTest('Pillow is not installed in this Python environment')

        bmp_buf = io.BytesIO()
        image_mod.new('RGB', (32, 24), (10, 40, 80)).save(bmp_buf, format='BMP')
        bmp_bytes = bmp_buf.getvalue()

        static_gif_buf = io.BytesIO()
        image_mod.new('RGB', (20, 10), (120, 60, 30)).save(static_gif_buf, format='GIF')
        static_gif_bytes = static_gif_buf.getvalue()

        png_buf = io.BytesIO()
        image_mod.new('RGB', (32, 24), (10, 40, 80)).save(png_buf, format='PNG')
        png_bytes = png_buf.getvalue()

        jpeg_buf = io.BytesIO()
        image_mod.new('RGB', (32, 24), (10, 40, 80)).save(jpeg_buf, format='JPEG')
        jpeg_bytes = jpeg_buf.getvalue()

        # Unchanged-bytes controls pass through byte-for-byte with no loss.
        control_lost = []
        self.assertEqual(media.prepare_image(png_bytes, 'image/png', path='/work/ok.png', lost=control_lost),
                         ('image/png', png_bytes, None))
        self.assertEqual(media.prepare_image(jpeg_bytes, 'image/jpeg', path='/work/ok.jpg', lost=control_lost),
                         ('image/jpeg', jpeg_bytes, None))
        self.assertEqual(control_lost, [])

        # BMP -> JPEG at identical dimensions reports exactly one re-encoding loss.
        bmp_lost = []
        bmp_mime, bmp_out, _ = media.prepare_image(bmp_bytes, 'image/bmp', path='/work/shot.bmp', lost=bmp_lost)
        self.assertEqual(bmp_mime, 'image/jpeg')
        self.assertEqual(media.probe_image(bmp_out), ('image/jpeg', 32, 24))
        self.assertNotEqual(bmp_out, bmp_bytes)
        self.assertEqual(len(bmp_lost), 1)
        self.assertIn('Re-encoded image (/work/shot.bmp) as image/jpeg', bmp_lost[0])

        # Static GIF -> PNG at identical dimensions reports exactly one re-encoding loss.
        gif_lost = []
        gif_mime, gif_out, _ = media.prepare_image(static_gif_bytes, 'image/gif', path='/work/icon.gif', lost=gif_lost)
        self.assertEqual(gif_mime, 'image/png')
        self.assertEqual(media.probe_image(gif_out), ('image/png', 20, 10))
        self.assertEqual(len(gif_lost), 1)
        self.assertIn('Re-encoded image (/work/icon.gif) as image/png', gif_lost[0])

        # Resized BMP reports only its resize loss (no duplicate re-encoding loss).
        big_bmp_buf = io.BytesIO()
        image_mod.new('RGB', (2048, 2048), (5, 10, 15)).save(big_bmp_buf, format='BMP')
        big_bmp_lost = []
        big_mime, big_out, _ = media.prepare_image(big_bmp_buf.getvalue(), 'image/bmp', path='/work/big.bmp', lost=big_bmp_lost)
        self.assertEqual(big_mime, 'image/jpeg')
        self.assertEqual(media.probe_image(big_out), ('image/jpeg', 1600, 1600))
        self.assertEqual(len(big_bmp_lost), 1)
        self.assertIn('Resized image (/work/big.bmp)', big_bmp_lost[0])
