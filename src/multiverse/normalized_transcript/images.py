"""Shared image probing, scaling and re-encoding for normalized transcript writers.

Probing PNG, JPEG, WebP and GIF runs in pure Python so already-fitting images
pass through byte-for-byte without importing Pillow. Pillow is imported lazily
only when resizing, transcoding or inspecting other formats.
"""
from __future__ import annotations

from dataclasses import dataclass
import io
import math
import struct
from typing import Callable, Literal
import warnings


@dataclass(frozen=True, kw_only=True)
class ImageProbe:
    """Header-level facts read from raw image bytes."""

    mime_type: str
    width: int
    height: int
    has_alpha: bool | None = None
    animated: bool | None = None
    exif_orientation: int | None = None


@dataclass(frozen=True, kw_only=True)
class ImageFitResult:
    """Outcome of fitting an image to a target harness's limits; never raises on bad bytes."""

    ok: bool
    data: bytes = b''
    mime_type: str = ''
    width: int = 0
    height: int = 0
    original_width: int | None = None
    original_height: int | None = None
    changed: bool = False
    animated: bool = False
    error: Literal['unavailable', 'invalid_image', 'too_large'] | None = None
    reason: str = ''


_FORMAT_TO_MIME: dict[str, str] = {
    'PNG': 'image/png',
    'JPEG': 'image/jpeg',
    'WEBP': 'image/webp',
    'GIF': 'image/gif',
    'BMP': 'image/bmp',
    'TIFF': 'image/tiff',
}

_MIME_TO_FORMAT: dict[str, str] = {
    'image/png': 'PNG',
    'image/jpeg': 'JPEG',
    'image/webp': 'WEBP',
    'image/gif': 'GIF',
}


def _parse_tiff_orientation(tiff: bytes) -> int | None:
    if len(tiff) < 8:
        return None
    if tiff[:2] == b'II':
        endian = '<'
    elif tiff[:2] == b'MM':
        endian = '>'
    else:
        return None
    magic, ifd_offset = struct.unpack(endian + 'HI', tiff[2:8])
    if magic != 42 or ifd_offset < 8 or ifd_offset + 2 > len(tiff):
        return None
    count = struct.unpack(endian + 'H', tiff[ifd_offset:ifd_offset + 2])[0]
    pos = ifd_offset + 2
    for _ in range(min(count, 256)):
        if pos + 12 > len(tiff):
            return None
        tag, field_type, num_values = struct.unpack(endian + 'HHI', tiff[pos:pos + 8])
        if tag == 0x0112 and field_type == 3 and num_values >= 1:
            value = struct.unpack(endian + 'H', tiff[pos + 8:pos + 10])[0]
            return value if 1 <= value <= 8 else None
        pos += 12
    return None


def _probe_png(data: bytes) -> ImageProbe | None:
    if len(data) < 24 or data[:8] != b'\x89PNG\r\n\x1a\n' or data[12:16] != b'IHDR':
        return None
    width, height = struct.unpack('>II', data[16:24])
    if width <= 0 or height <= 0:
        return None
    color_type = data[25] if len(data) > 25 else 2
    has_alpha = color_type in (4, 6)
    animated = False
    pos = 8
    while pos + 12 <= len(data):
        length = struct.unpack('>I', data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        chunk_end = pos + 12 + length
        if chunk_end > len(data):
            break
        if ctype == b'tRNS':
            has_alpha = True
        elif ctype == b'acTL' and length >= 4:
            num_frames = struct.unpack('>I', data[pos + 8:pos + 12])[0]
            animated = num_frames > 1
        elif ctype in (b'IDAT', b'IEND'):
            break
        pos = chunk_end
    return ImageProbe(mime_type='image/png', width=width, height=height, has_alpha=has_alpha, animated=animated)


def _probe_jpeg(data: bytes) -> ImageProbe | None:
    if len(data) < 4 or data[:2] != b'\xff\xd8':
        return None
    pos = 2
    orientation = None
    sof_markers = frozenset({
        0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
    })
    while pos + 1 < len(data):
        while pos < len(data) and data[pos] != 0xFF:
            pos += 1
        while pos < len(data) and data[pos] == 0xFF:
            pos += 1
        if pos >= len(data):
            return None
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if marker in (0xD9, 0xDA):
            return None
        if pos + 2 > len(data):
            return None
        seg_len = struct.unpack('>H', data[pos:pos + 2])[0]
        if seg_len < 2 or pos + seg_len > len(data):
            return None
        if marker == 0xE1 and orientation is None:
            payload = data[pos + 2:pos + seg_len]
            if payload.startswith(b'Exif\x00\x00'):
                orientation = _parse_tiff_orientation(payload[6:])
        elif marker in sof_markers and seg_len >= 7:
            height, width = struct.unpack('>HH', data[pos + 3:pos + 7])
            if width <= 0 or height <= 0:
                return None
            return ImageProbe(
                mime_type='image/jpeg', width=width, height=height,
                has_alpha=False, animated=False, exif_orientation=orientation,
            )
        pos += seg_len
    return None


def _probe_webp(data: bytes) -> ImageProbe | None:
    if len(data) < 20 or data[:4] != b'RIFF' or data[8:12] != b'WEBP':
        return None
    chunk = data[12:16]
    if chunk == b'VP8 ' and len(data) >= 30 and data[23:26] == b'\x9d\x01\x2a':
        raw_w, raw_h = struct.unpack('<HH', data[26:30])
        width, height = raw_w & 0x3FFF, raw_h & 0x3FFF
        if width <= 0 or height <= 0:
            return None
        return ImageProbe(mime_type='image/webp', width=width, height=height, has_alpha=False, animated=False)
    if chunk == b'VP8L' and len(data) >= 25 and data[20] == 0x2F:
        bits = struct.unpack('<I', data[21:25])[0]
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        has_alpha = bool((bits >> 28) & 1)
        return ImageProbe(mime_type='image/webp', width=width, height=height, has_alpha=has_alpha, animated=False)
    if chunk == b'VP8X' and len(data) >= 30:
        flags = data[20]
        width = int.from_bytes(data[24:27], 'little') + 1
        height = int.from_bytes(data[27:30], 'little') + 1
        has_alpha = bool(flags & 0x10)
        animated = bool(flags & 0x02)
        orientation = None
        if flags & 0x08:
            pos = 12
            while pos + 8 <= len(data):
                fourcc = data[pos:pos + 4]
                size = struct.unpack('<I', data[pos + 4:pos + 8])[0]
                end = pos + 8 + size
                if end > len(data):
                    break
                if fourcc == b'EXIF':
                    payload = data[pos + 8:end]
                    tiff = payload[6:] if payload.startswith(b'Exif\x00\x00') else payload
                    orientation = _parse_tiff_orientation(tiff)
                    break
                pos = end + (size & 1)
        return ImageProbe(
            mime_type='image/webp', width=width, height=height,
            has_alpha=has_alpha, animated=animated, exif_orientation=orientation,
        )
    return None


def _probe_gif(data: bytes) -> ImageProbe | None:
    if len(data) < 13 or data[:6] not in (b'GIF87a', b'GIF89a'):
        return None
    width, height = struct.unpack('<HH', data[6:10])
    if width <= 0 or height <= 0:
        return None
    packed = data[10]
    pos = 13
    if packed & 0x80:
        pos += 3 * (1 << ((packed & 0x07) + 1))
    frames = 0
    has_alpha = False
    while pos < len(data):
        marker = data[pos]
        pos += 1
        if marker == 0x3B:  # Trailer
            break
        if marker == 0x2C:  # Image descriptor
            if pos + 9 > len(data):
                break
            frames += 1
            lct_packed = data[pos + 8]
            pos += 9
            if lct_packed & 0x80:
                pos += 3 * (1 << ((lct_packed & 0x07) + 1))
            if pos >= len(data):
                break
            pos += 1  # LZW minimum code size
            while pos < len(data):
                block_len = data[pos]
                pos += 1
                if block_len == 0:
                    break
                pos += block_len
            if frames >= 2 and has_alpha:
                break
        elif marker == 0x21:  # Extension
            if pos >= len(data):
                break
            label = data[pos]
            pos += 1
            if label == 0xF9 and pos + 5 <= len(data) and data[pos] == 4:
                if data[pos + 1] & 0x01:
                    has_alpha = True
            while pos < len(data):
                block_len = data[pos]
                pos += 1
                if block_len == 0:
                    break
                pos += block_len
        else:
            break
    return ImageProbe(mime_type='image/gif', width=width, height=height, has_alpha=has_alpha, animated=frames > 1)


def probe_image(data: bytes, *, allow_pillow: bool = False, max_source_pixels: int | None = 100_000_000) -> ImageProbe | None:
    """Inspect raw image bytes and return header facts, or None if unrecognized/corrupt.

    PNG, JPEG, WebP and GIF are probed in pure Python without importing Pillow.
    """
    if not isinstance(data, (bytes, bytearray)) or not data:
        return None
    raw = bytes(data)
    for parser in (_probe_png, _probe_jpeg, _probe_webp, _probe_gif):
        found = parser(raw)
        if found is not None:
            return found
    if not allow_pillow:
        return None
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            with Image.open(io.BytesIO(raw)) as img:
                width, height = img.size
                if width <= 0 or height <= 0:
                    return None
                if max_source_pixels is not None and width * height > max_source_pixels:
                    return None
                mime = _FORMAT_TO_MIME.get((img.format or '').upper())
                if not mime:
                    return None
                animated = bool(getattr(img, 'is_animated', False) and getattr(img, 'n_frames', 1) > 1)
                has_alpha = img.mode in ('RGBA', 'LA', 'PA') or ('transparency' in img.info)
                return ImageProbe(mime_type=mime, width=width, height=height, has_alpha=has_alpha, animated=animated)
    except Exception:
        return None


def _compute_target_size(
    width: int,
    height: int,
    *,
    target_size: tuple[int, int] | None,
    size_fn: Callable[[int, int], tuple[int, int]] | None,
    max_side: int | None,
    max_pixels: int | None,
) -> tuple[int, int]:
    tw, th = width, height
    if target_size is not None:
        tw, th = max(1, int(target_size[0])), max(1, int(target_size[1]))
    elif size_fn is not None:
        rw, rh = size_fn(tw, th)
        tw, th = max(1, int(rw)), max(1, int(rh))
    if max_side is not None and max(tw, th) > max_side:
        scale = max_side / max(tw, th)
        tw = max(1, int(round(tw * scale)))
        th = max(1, int(round(th * scale)))
        if max(tw, th) > max_side:
            tw = min(tw, max_side)
            th = min(th, max_side)
    if max_pixels is not None and tw * th > max_pixels:
        scale = math.sqrt(max_pixels / (tw * th))
        tw = max(1, int(tw * scale))
        th = max(1, int(th * scale))
        while tw * th > max_pixels and max(tw, th) > 1:
            if tw >= th:
                tw -= 1
            else:
                th -= 1
    return tw, th


def _has_alpha(img) -> bool:
    return img.mode in ('RGBA', 'LA', 'PA') or (img.mode == 'P' and 'transparency' in img.info)


def _flatten_white(img, Image):
    if img.mode == 'RGB':
        return img
    if _has_alpha(img):
        rgba = img.convert('RGBA')
        bg = Image.new('RGB', rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.getchannel('A'))
        return bg
    return img.convert('RGB')


def _save_image(img, mime: str, Image, *, quality: int, webp_lossless: bool,
                exif: bytes | None, icc: bytes | None) -> bytes:
    fmt = _MIME_TO_FORMAT[mime]
    prepared = img
    kwargs: dict = {}
    if fmt == 'JPEG':
        prepared = _flatten_white(img, Image)
        kwargs = {'quality': quality, 'optimize': True}
    elif fmt == 'PNG':
        if img.mode not in ('RGB', 'RGBA', 'L', 'LA'):
            prepared = img.convert('RGBA' if _has_alpha(img) else 'RGB')
        kwargs = {'optimize': True}
    elif fmt == 'WEBP':
        if img.mode not in ('RGB', 'RGBA'):
            prepared = img.convert('RGBA' if _has_alpha(img) else 'RGB')
        kwargs = {'lossless': webp_lossless, 'quality': quality}
    elif fmt == 'GIF':
        prepared = img.convert('P', palette=Image.Palette.ADAPTIVE)

    meta: dict = {}
    if exif and fmt in ('JPEG', 'PNG', 'WEBP'):
        meta['exif'] = exif
    if icc and fmt in ('JPEG', 'PNG', 'WEBP'):
        meta['icc_profile'] = icc

    if meta:
        buf = io.BytesIO()
        try:
            prepared.save(buf, format=fmt, **kwargs, **meta)
            return buf.getvalue()
        except Exception:
            pass
    buf = io.BytesIO()
    prepared.save(buf, format=fmt, **kwargs)
    return buf.getvalue()


def fit_image(
    data: bytes,
    *,
    allowed_mimes: tuple[str, ...] = ('image/png', 'image/jpeg', 'image/webp'),
    max_side: int | None = None,
    max_pixels: int | None = None,
    max_bytes: int | None = None,
    target_size: tuple[int, int] | None = None,
    size_fn: Callable[[int, int], tuple[int, int]] | None = None,
    convert_gif_to_png: bool = False,
    flatten_animated: bool = True,
    auto_orient: bool = True,
    preserve_exif: bool = False,
    preserve_rgb_icc: bool = False,
    resample: Literal['lanczos', 'bilinear'] = 'lanczos',
    jpeg_quality: int = 85,
    webp_lossless: bool = False,
    max_source_pixels: int | None = 100_000_000,
) -> ImageFitResult:
    """Fit raw image bytes to caller-supplied limits, returning unchanged bytes when already in bounds."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        return ImageFitResult(ok=False, error='invalid_image', reason='Empty or non-bytes image input')
    raw = bytes(data)
    allowed = tuple(m for m in allowed_mimes if m in _MIME_TO_FORMAT)
    if not allowed:
        return ImageFitResult(ok=False, error='invalid_image', reason='No supported output MIME types allowed')

    probe = probe_image(raw, allow_pillow=False)
    if probe is not None:
        tw, th = _compute_target_size(
            probe.width, probe.height,
            target_size=target_size, size_fn=size_fn, max_side=max_side, max_pixels=max_pixels,
        )
        needs_gif_convert = convert_gif_to_png and probe.mime_type == 'image/gif'
        needs_anim_flatten = flatten_animated and bool(probe.animated)
        needs_orient = auto_orient and probe.exif_orientation not in (None, 1)
        fits_bytes = max_bytes is None or len(raw) <= max_bytes
        if (probe.mime_type in allowed and not needs_gif_convert and not needs_anim_flatten
                and not needs_orient and fits_bytes and (tw, th) == (probe.width, probe.height)):
            return ImageFitResult(
                ok=True, data=raw, mime_type=probe.mime_type,
                width=probe.width, height=probe.height,
                original_width=probe.width, original_height=probe.height,
                changed=False, animated=bool(probe.animated),
            )

    try:
        from PIL import Image, ImageOps
    except ImportError:
        return ImageFitResult(ok=False, error='unavailable', reason='Pillow is not installed')

    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            with Image.open(io.BytesIO(raw)) as opened:
                orig_w, orig_h = opened.size
                if orig_w <= 0 or orig_h <= 0:
                    return ImageFitResult(ok=False, error='invalid_image', reason='Image has zero dimensions')
                if max_source_pixels is not None and orig_w * orig_h > max_source_pixels:
                    return ImageFitResult(
                        ok=False, original_width=orig_w, original_height=orig_h,
                        error='too_large', reason=f'Source image exceeds {max_source_pixels} pixels',
                    )
                animated = bool(getattr(opened, 'is_animated', False) and getattr(opened, 'n_frames', 1) > 1)
                src_mime = _FORMAT_TO_MIME.get((opened.format or '').upper(), '')
                raw_exif = opened.info.get('exif') if (preserve_exif and not auto_orient) else None
                exif_bytes = raw_exif if isinstance(raw_exif, bytes) and raw_exif else None
                raw_icc = opened.info.get('icc_profile') if preserve_rgb_icc else None
                icc_bytes = (
                    raw_icc if isinstance(raw_icc, bytes) and len(raw_icc) >= 20 and raw_icc[16:20] == b'RGB '
                    else None
                )
                if animated and flatten_animated:
                    opened.seek(0)
                opened.load()
                img = opened.copy()
    except Exception as error:
        return ImageFitResult(ok=False, error='invalid_image', reason=f'Could not decode image: {error}')

    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            if auto_orient:
                try:
                    img = ImageOps.exif_transpose(img)
                except Exception:
                    pass

            tw, th = _compute_target_size(
                img.width, img.height,
                target_size=target_size, size_fn=size_fn, max_side=max_side, max_pixels=max_pixels,
            )
            resampling = Image.Resampling.BILINEAR if resample == 'bilinear' else Image.Resampling.LANCZOS
            if (tw, th) != img.size:
                img = img.resize((tw, th), resampling)

            if src_mime == 'image/gif' and (convert_gif_to_png or animated or 'image/gif' not in allowed):
                out_mime = (
                    'image/png' if 'image/png' in allowed
                    else ('image/jpeg' if 'image/jpeg' in allowed else allowed[0])
                )
            elif src_mime in allowed:
                out_mime = src_mime
            elif _has_alpha(img) and 'image/png' in allowed:
                out_mime = 'image/png'
            elif 'image/jpeg' in allowed:
                out_mime = 'image/jpeg'
            else:
                out_mime = allowed[0]

            out = _save_image(img, out_mime, Image, quality=jpeg_quality, webp_lossless=webp_lossless,
                              exif=exif_bytes, icc=icc_bytes)

            if max_bytes is not None and len(out) > max_bytes:
                cur = img
                if 'image/jpeg' in allowed:
                    qualities = tuple(dict.fromkeys([jpeg_quality, 75, 65, 55, 45, 35, 25]))
                    qualities = tuple(q for q in qualities if q <= jpeg_quality)
                    for q in qualities:
                        candidate = _save_image(cur, 'image/jpeg', Image, quality=q, webp_lossless=False,
                                                exif=exif_bytes, icc=icc_bytes)
                        if len(candidate) <= max_bytes:
                            return ImageFitResult(
                                ok=True, data=candidate, mime_type='image/jpeg',
                                width=cur.width, height=cur.height,
                                original_width=orig_w, original_height=orig_h,
                                changed=True, animated=animated,
                            )
                    for _ in range(8):
                        if max(cur.width, cur.height) <= 16:
                            break
                        cur = cur.resize((max(1, int(cur.width * 0.85)), max(1, int(cur.height * 0.85))), resampling)
                        for q in (75, 55, 35, 25):
                            candidate = _save_image(cur, 'image/jpeg', Image, quality=q, webp_lossless=False,
                                                    exif=exif_bytes, icc=icc_bytes)
                            if len(candidate) <= max_bytes:
                                return ImageFitResult(
                                    ok=True, data=candidate, mime_type='image/jpeg',
                                    width=cur.width, height=cur.height,
                                    original_width=orig_w, original_height=orig_h,
                                    changed=True, animated=animated,
                                )
                else:
                    for _ in range(8):
                        if max(cur.width, cur.height) <= 16:
                            break
                        cur = cur.resize((max(1, int(cur.width * 0.85)), max(1, int(cur.height * 0.85))), resampling)
                        candidate = _save_image(cur, out_mime, Image, quality=jpeg_quality, webp_lossless=webp_lossless,
                                                exif=exif_bytes, icc=icc_bytes)
                        if len(candidate) <= max_bytes:
                            return ImageFitResult(
                                ok=True, data=candidate, mime_type=out_mime,
                                width=cur.width, height=cur.height,
                                original_width=orig_w, original_height=orig_h,
                                changed=True, animated=animated,
                            )
                return ImageFitResult(
                    ok=False, original_width=orig_w, original_height=orig_h,
                    animated=animated, error='too_large',
                    reason=f'Image still exceeds {max_bytes} bytes after shrinking',
                )

            return ImageFitResult(
                ok=True, data=out, mime_type=out_mime,
                width=img.width, height=img.height,
                original_width=orig_w, original_height=orig_h,
                changed=True, animated=animated,
            )
    except Exception as error:
        return ImageFitResult(
            ok=False, original_width=orig_w, original_height=orig_h,
            animated=animated, error='invalid_image',
            reason=f'Could not encode image: {error}',
        )
