"""Focused tests for the shared normalized-transcript image helper."""
import base64
import io
import subprocess
import sys
import unittest
from unittest.mock import patch

try:
    from PIL import Image
except ImportError:
    Image = None

from multiverse.normalized_transcript.images import ImageFitResult, fit_image, probe_image

# Minimal valid 1x1 RGB PNG (no Pillow required to construct).
_TINY_PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC'
)


def _png_bytes(width: int, height: int, *, mode: str = 'RGB', color=(10, 20, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new(mode, (width, height), color).save(buf, format='PNG')
    return buf.getvalue()


def _jpeg_bytes(width: int, height: int, *, orientation: int | None = None, icc: bytes | None = None) -> bytes:
    buf = io.BytesIO()
    img = Image.new('RGB', (width, height), (200, 100, 50))
    kwargs: dict = {'format': 'JPEG', 'quality': 95}
    if orientation is not None:
        exif = img.getexif()
        exif[0x0112] = orientation
        kwargs['exif'] = exif.tobytes()
    if icc is not None:
        kwargs['icc_profile'] = icc
    img.save(buf, **kwargs)
    return buf.getvalue()


def _webp_bytes(width: int, height: int, *, lossless: bool = True, alpha: bool = False) -> bytes:
    buf = io.BytesIO()
    mode = 'RGBA' if alpha else 'RGB'
    color = (10, 20, 30, 128) if alpha else (10, 20, 30)
    Image.new(mode, (width, height), color).save(buf, format='WEBP', lossless=lossless)
    return buf.getvalue()


def _gif_bytes(width: int, height: int, *, frames: int = 1) -> bytes:
    buf = io.BytesIO()
    imgs = [Image.new('RGB', (width, height), (i * 40, 20, 30)) for i in range(frames)]
    if frames > 1:
        imgs[0].save(buf, format='GIF', save_all=True, append_images=imgs[1:], duration=50, loop=0)
    else:
        imgs[0].save(buf, format='GIF')
    return buf.getvalue()


class NormalizedImagesTests(unittest.TestCase):
    def test_pure_python_probe_passthrough_and_missing_pillow_never_raise(self):
        """Pure-Python probing, in-bounds passthrough and missing-Pillow fallback must work without Pillow installed."""
        probe = probe_image(_TINY_PNG)
        self.assertIsNotNone(probe)
        self.assertEqual((probe.mime_type, probe.width, probe.height, probe.animated), ('image/png', 1, 1, False))

        code = (
            'import sys\n'
            'from multiverse.normalized_transcript.images import fit_image, probe_image\n'
            f'raw = {_TINY_PNG!r}\n'
            'p = probe_image(raw)\n'
            'assert p is not None and p.mime_type == "image/png" and (p.width, p.height) == (1, 1)\n'
            'r = fit_image(raw, max_side=2000, max_bytes=1_000_000)\n'
            'assert r.ok and not r.changed and r.data == raw\n'
            'assert "PIL" not in sys.modules\n'
        )
        completed = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)

        for bad in (b'', b'not an image at all'):
            with patch.dict(sys.modules, {'PIL': None, 'PIL.Image': None, 'PIL.ImageOps': None}):
                res = fit_image(bad)
            self.assertFalse(res.ok)
            self.assertIn(res.error, ('invalid_image', 'unavailable'))

        with patch.dict(sys.modules, {'PIL': None, 'PIL.Image': None, 'PIL.ImageOps': None}):
            no_pil = fit_image(_TINY_PNG, allowed_mimes=('image/jpeg',))
        self.assertIsInstance(no_pil, ImageFitResult)
        self.assertFalse(no_pil.ok)
        self.assertEqual(no_pil.error, 'unavailable')

    @unittest.skipIf(Image is None, 'Pillow is not installed')
    def test_probe_recognizes_png_jpeg_webp_and_gif_headers(self):
        """Pure-Python probing must match actual PNG, JPEG, WebP and GIF dimensions, alpha and animation flags."""
        samples = [
            ('image/png', 12, 8, True, False, _png_bytes(12, 8, mode='RGBA', color=(1, 2, 3, 128))),
            ('image/jpeg', 16, 10, False, False, _jpeg_bytes(16, 10, orientation=1)),
            ('image/webp', 14, 9, False, False, _webp_bytes(14, 9, lossless=False)),
            ('image/webp', 14, 9, True, False, _webp_bytes(14, 9, lossless=True, alpha=True)),
            ('image/gif', 10, 6, False, True, _gif_bytes(10, 6, frames=2)),
        ]
        for mime, w, h, alpha, anim, raw in samples:
            with self.subTest(mime=mime, alpha=alpha, anim=anim):
                probe = probe_image(raw)
                self.assertIsNotNone(probe)
                self.assertEqual((probe.mime_type, probe.width, probe.height, probe.animated), (mime, w, h, anim))
                if mime != 'image/gif':
                    self.assertEqual(probe.has_alpha, alpha)

    @unittest.skipIf(Image is None, 'Pillow is not installed')
    def test_fit_scales_converts_and_respects_budget_and_orientation(self):
        """Scaling, EXIF orientation, animated GIF flattening, byte-budget JPEG fallback and metadata flags must match caller limits."""
        rotated = _jpeg_bytes(40, 20, orientation=6)
        self.assertEqual(probe_image(rotated).exif_orientation, 6)

        oriented = fit_image(rotated, max_side=2000, auto_orient=True)
        self.assertTrue(oriented.ok and oriented.changed)
        self.assertEqual((oriented.width, oriented.height), (20, 40))
        self.assertEqual((oriented.original_width, oriented.original_height), (40, 20))
        self.assertIsNone(probe_image(oriented.data).exif_orientation)

        fake_rgb_icc = b'\x00' * 16 + b'RGB ' + b'\x00' * 20
        with_meta = _jpeg_bytes(40, 20, orientation=6, icc=fake_rgb_icc)
        codex_fit = fit_image(
            with_meta, size_fn=lambda w, h: (w // 2, h // 2),
            auto_orient=False, preserve_exif=True, preserve_rgb_icc=True, resample='bilinear',
        )
        self.assertTrue(codex_fit.ok and codex_fit.changed)
        self.assertEqual((codex_fit.width, codex_fit.height), (20, 10))
        self.assertEqual(probe_image(codex_fit.data).exif_orientation, 6)

        anim_gif = _gif_bytes(30, 20, frames=3)
        gif_fit = fit_image(anim_gif, allowed_mimes=('image/png', 'image/jpeg', 'image/webp', 'image/gif'), convert_gif_to_png=True)
        self.assertTrue(gif_fit.ok and gif_fit.changed and gif_fit.animated)
        self.assertEqual(gif_fit.mime_type, 'image/png')

        noisy = Image.effect_noise((300, 300), 100).convert('RGBA')
        buf = io.BytesIO()
        noisy.save(buf, format='PNG')
        big_png = buf.getvalue()
        budget = fit_image(big_png, max_bytes=15_000, allowed_mimes=('image/png', 'image/jpeg'))
        self.assertTrue(budget.ok and budget.changed)
        self.assertLessEqual(len(budget.data), 15_000)
        self.assertEqual(budget.mime_type, 'image/jpeg')

        capped = fit_image(_png_bytes(200, 100), max_pixels=5000)
        self.assertTrue(capped.ok and capped.changed)
        self.assertLessEqual(capped.width * capped.height, 5000)

    @unittest.skipIf(Image is None, 'Pillow is not installed')
    def test_fit_fails_closed_on_corrupt_or_oversized_images(self):
        """Corrupt bytes, oversized pixel counts and impossible byte budgets must return typed failures without raising."""
        corrupt = fit_image(b'not an image at all')
        self.assertFalse(corrupt.ok)
        self.assertEqual(corrupt.error, 'invalid_image')

        bomb = fit_image(_png_bytes(100, 100), max_side=50, max_source_pixels=1000)
        self.assertFalse(bomb.ok)
        self.assertEqual(bomb.error, 'too_large')

        impossible = fit_image(_png_bytes(200, 200), max_bytes=10)
        self.assertFalse(impossible.ok)
        self.assertEqual(impossible.error, 'too_large')

        # Extreme aspect ratios that exceed JPEG/WebP dimension limits must return typed failures, never raise.
        tall_webp = fit_image(_png_bytes(30, 17_000), allowed_mimes=('image/webp',))
        self.assertFalse(tall_webp.ok)
        self.assertEqual(tall_webp.error, 'invalid_image')

        tall_jpeg = fit_image(_png_bytes(40, 70_000), max_bytes=100, allowed_mimes=('image/jpeg',))
        self.assertFalse(tall_jpeg.ok)
        self.assertIn(tall_jpeg.error, ('invalid_image', 'too_large'))

    @unittest.skipIf(Image is None, 'Pillow is not installed')
    def test_fit_flattens_animated_gif_to_first_frame(self):
        """Animated GIFs must be detected, reported animated=True, and flattened to a non-animated first-frame PNG."""
        f1 = Image.new('RGB', (24, 24), (200, 10, 10))
        f2 = Image.new('RGB', (24, 24), (10, 10, 200))
        buf = io.BytesIO()
        f1.save(buf, format='GIF', save_all=True, append_images=[f2], duration=50, loop=0)
        anim_gif = buf.getvalue()

        res = fit_image(anim_gif, allowed_mimes=('image/png', 'image/gif'), flatten_animated=True)
        self.assertTrue(res.ok and res.changed and res.animated)
        self.assertEqual(res.mime_type, 'image/png')
        probed = probe_image(res.data)
        self.assertIsNotNone(probed)
        self.assertEqual(probed.mime_type, 'image/png')
        self.assertFalse(probed.animated)


if __name__ == '__main__':
    unittest.main()
