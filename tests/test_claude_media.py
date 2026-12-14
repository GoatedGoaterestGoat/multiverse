"""Claude's content and the normalized parts stand for each other, and a part Claude can't take never stops a session."""
import base64
import io
import unittest

from PIL import Image

from multiverse.harnesses.claude.normalize import media
from multiverse.harnesses.claude.normalize.context import Context
from multiverse.normalized_transcript import AudioPart, FilePart, ImagePart, OpaquePayload, ResourceLinkPart, ResourcePart, TextPart

PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==')
JPEG = (b'\xff\xd8\xff\xc0\x00\x11\x08\x00\x01\x00\x01\x03' + bytes(9) + b'\xff\xd9')  # 1 by 1, as far as its header goes

MOTION, DETAIL = 'the motion of an animated image', 'detail of an image that was changed to fit Claude'

def inline(data, kind='image', media_type='image/png', **fields):
    return {'type': kind, 'source': {'type': 'base64', 'media_type': media_type, 'data': data}, **fields}


class ClaudeMediaTest(unittest.TestCase):
    def test_stored_content_comes_back_as_it_was(self):
        """The model is sent this content on every later request, so a changed byte is a different history for it."""
        encoded = base64.b64encode(PNG).decode()
        for content, kinds in (
                ('', []), ('One text', ['text']), ([{'type': 'text', 'text': 'a'}, {'type': 'text', 'text': ''}], ['text', 'text']),
                ([{'type': 'text', 'text': 'Look'}, inline(encoded)], ['text', 'image']),
                ([inline(encoded, 'document', 'application/pdf', title='a.pdf')], ['file']),
                ([{'type': 'document', 'source': {'type': 'text', 'media_type': 'text/plain', 'data': 'é'}}], ['file']),
                ([{'type': 'tool_reference', 'tool_name': 'Read'}], ['opaque']),
                ([inline(encoded.rstrip('=') + '=!')], ['opaque']), ([inline(None)], ['opaque']),
                ([{'type': 'text'}], ['opaque']),
                ([{'type': 'image', 'source': {'type': 'url', 'url': 'https://x/a.png'}}], ['opaque'])):
            with self.subTest(content):
                ctx = Context()
                parts = media.to_parts(content)
                self.assertEqual([part.kind for part in parts], kinds)
                self.assertEqual((media.to_content(parts, ctx), ctx.losses()), (content, ()))

        self.assertEqual(media.to_content(media.to_parts(['words', {'type': 'text', 'text': 'a'}]), Context()), 'a')

    def test_what_claude_cannot_take_is_a_note_in_its_place(self):
        """An image over Claude's limit stops the session on every turn, before anything is sent. Other media the API refuses
        is removed by Claude, which leaves nobody told."""
        largest = media.LARGEST // 4 * 3 + 1
        for part, kept, said in (
                (ImagePart(data=PNG), 'image', None),
                (ImagePart(mime_type='image/png', data=bytes(largest), path='/p/big.png'), 'text', '/p/big.png'),
                (ImagePart(mime_type='image/bmp', data=b'BM'), 'text', "can't be read"),
                (ImagePart(mime_type='image/jpg', data=JPEG), 'image', None),
                (ImagePart(mime_type='image/png', data=JPEG), 'image', None),
                (FilePart(mime_type='application/pdf; charset=binary', data=b'%PDF-1'), 'document', None),
                (ImagePart(path='/p/a.png', missing=True), 'text', '/p/a.png'),
                (ImagePart(file_id='file_1'), 'text', 'file_1'),
                (AudioPart(mime_type='audio/wav', data=b'RIFF', path='/p/a.wav'), 'text', '/p/a.wav'),
                (FilePart(mime_type='video/mp4', data=b'x', name='a.mp4'), 'text', 'a.mp4'),
                (FilePart(mime_type='text/csv', data=b'\xff\xfe'), 'text', 'text'),
                (ResourcePart(uri='db://a', data=PNG), 'image', None)):
            with self.subTest(part=part.kind, kept=kept, said=said):
                ctx = Context(harness='codex')
                content = media.to_content((TextPart(text='a'), part), ctx)
                self.assertEqual([block['type'] for block in content], ['text', kept])
                self.assertEqual(len(ctx.losses()), int(said is not None))
                self.assertIn(said or '', content[1].get('text', ''))
                if kept == 'image':  # the API refuses one whose bytes aren't of the type it is given
                    self.assertEqual(content[1]['source']['media_type'], 'image/jpeg' if part.data[:1] == b'\xff' else 'image/png')

    def test_an_image_claude_would_not_take_is_made_to_fit(self):
        """A screenshot of another harness can be larger than Claude takes, and Claude shrinks only what it is given
        itself: a stored one stops the session."""
        buffer = io.BytesIO()
        Image.effect_noise((2600, 1300), 90).convert('RGB').save(buffer, 'BMP')
        ctx = Context(harness='codex')
        block, = media.to_content((ImagePart(mime_type='image/bmp', data=buffer.getvalue()),), ctx)
        shown = Image.open(io.BytesIO(base64.b64decode(block['source']['data'])))
        self.assertEqual((shown.size, f'image/{shown.format.lower()}'), ((2000, 1000), block['source']['media_type']))
        self.assertLessEqual(len(block['source']['data']), media.LARGEST)
        self.assertEqual(len(ctx.losses()), 1)

    def test_what_an_image_loses_is_named_also_when_it_keeps_its_size(self):
        """The person is told only by `lost` that an animation became one picture, or that fine text in a screenshot blurred.
        And a note for an image that lost nothing hides the ones that matter."""
        def stored(image, kind, **more):
            buffer = io.BytesIO()
            image.save(buffer, kind, **more)
            return buffer.getvalue()
        red, blue, noise = Image.new('RGB', (8, 4), 'red'), Image.new('RGB', (8, 4), 'blue'), Image.effect_noise((1300, 1300), 90)
        for name, data, size, losses in (
                ('untouched', stored(red, 'JPEG'), (8, 4), []),
                ('another type, pixel for pixel', stored(Image.new('RGBA', (8, 4), (255, 0, 0, 9)), 'TIFF'), (8, 4), []),
                ('an animation', stored(red, 'GIF', save_all=True, append_images=[blue]), (8, 4), [MOTION]),
                ('compressed', stored(Image.merge('RGB', [noise] * 2 + [noise.rotate(90)]), 'PNG'), (1300, 1300), [DETAIL]),
                ('a type that Claude has only with loss', stored(red, 'BMP'), (8, 4), [DETAIL]),
                ('smaller', stored(Image.new('RGB', (2400, 1200)), 'PNG'), (2000, 1000), [DETAIL])):
            with self.subTest(name):
                ctx = Context(harness='codex')
                block, = media.to_content((ImagePart(mime_type='image/png', data=data),), ctx)
                self.assertEqual(Image.open(io.BytesIO(base64.b64decode(block['source']['data']))).size, size)
                self.assertEqual(list(ctx.losses()), losses)

    def test_an_assistants_message_holds_only_text(self):
        """The API refuses a conversation in which the assistant said an image."""
        ctx = Context()
        texts = media.to_texts((TextPart(text='Here'), ImagePart(mime_type='image/png', data=PNG, path='/p/a.png'),
                                ResourceLinkPart(uri='db://a', name='A'), OpaquePayload(format='x', data=b'', harness='codex')), ctx)
        self.assertEqual((texts[0], len(texts), len(ctx.losses())), ('Here', 3, 2))
        self.assertIn('/p/a.png', texts[1])
        self.assertIn('db://a', texts[2])

    def test_a_repeated_loss_is_one_line(self):
        """A long conversation drops the same field hundreds of times, and the list is read by a person."""
        ctx = Context()
        for _ in range(1200):
            ctx.lost('shell', 'tty')
        ctx.lost('the title')
        self.assertEqual(ctx.losses(), ('shell: tty is left out (1,200 times)', 'the title'))


if __name__ == '__main__':
    unittest.main()
