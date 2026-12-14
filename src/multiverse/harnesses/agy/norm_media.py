"""Media written into an Antigravity conversation: what it accepts, and the files a new conversation brings along.

Antigravity keeps media as files and stores each one's absolute URI, so a written conversation returns its media as files
beside its database. The limits are Antigravity CLI 1.5.30's own, read from its binary:

- An attachment holds at most 10 MiB, and a video 50 MiB (`model.mediaFromBytes`).
- An image is refused above 32,768 pixels a side or 100 million in all (`media.checkDecodedImageBounds`).
- `MediaCompressionConfig` can ask for smaller images. The CLI sets none by default, so an image within the limits is kept
  byte for byte.

A GIF becomes a PNG of its first frame, as the CLI does with one that is attached. An image with another type's header, or
one that can't be decoded to its end, is left out with a note, as Antigravity refuses it (`media.ValidateBinaryMedia`).
Sizes are read and images made smaller by the helper all writers share. Nothing here writes to disk.
"""
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
import hashlib
import io
import mimetypes
from pathlib import Path, PurePosixPath
from typing import Any
import warnings

from ... import normalized_transcript as nt
from . import norm_formats as fmt
from . import proto


MAX_BYTES = 10 << 20
MAX_VIDEO_BYTES = 50 << 20
MAX_SIDE = 32_768
MAX_PIXELS = 100_000_000

_FAMILIES = ('image/', 'audio/', 'video/')
_DOCUMENTS = {
    'application/pdf': '.pdf', 'application/msword': '.doc', 'application/vnd.ms-excel': '.xls',
    'application/vnd.ms-powerpoint': '.ppt',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document': '.docx',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.template': '.dotx',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': '.xlsx',
    'application/vnd.openxmlformats-officedocument.presentationml.presentation': '.pptx',
    'application/vnd.oasis.opendocument.text': '.odt', 'application/vnd.oasis.opendocument.spreadsheet': '.ods',
    'application/vnd.oasis.opendocument.presentation': '.odp'}
_SUFFIXES = {
    **_DOCUMENTS, 'image/png': '.png', 'image/jpeg': '.jpg', 'image/gif': '.gif', 'image/webp': '.webp',
    'audio/wav': '.wav', 'audio/mpeg': '.mp3', 'video/mp4': '.mp4'}
_PNG_END = b'\0\0\0\0IEND\xaeB`\x82'
# The image types Antigravity checks the header of: those `probe_image` reads, and these by their first bytes. It decodes
# them all but BMP and icon files.
_MEASURED = frozenset({'image/png', 'image/jpeg', 'image/gif', 'image/webp'})
_MAGIC = {'image/tiff': (b'II*\0', b'MM\0*'), 'image/bmp': (b'BM',), 'image/x-icon': (b'\0\0\1\0',)}
_ALIASES = {'image/jpg': 'image/jpeg', 'image/pjpeg': 'image/jpeg', 'image/x-png': 'image/png',
            'image/x-ms-bmp': 'image/bmp', 'image/vnd.microsoft.icon': 'image/x-icon'}


@dataclass(frozen=True)
class Limits:
    """The largest image to store. `settings['media']` can lower them, as `MediaCompressionConfig` does."""
    max_bytes: int = MAX_BYTES
    max_side: int = MAX_SIDE
    max_pixels: int = MAX_PIXELS

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any] | None) -> 'Limits':
        limits = cls()
        for name in ('max_bytes', 'max_side'):
            asked = (settings or {}).get(name)
            if type(asked) is int and asked > 0:
                limits = replace(limits, **{name: min(asked, getattr(limits, name))})
        return limits

    def allow(self, data: bytes, image: nt.ImageProbe) -> bool:
        return (len(data) <= self.max_bytes and max(image.width, image.height) <= self.max_side
                and image.width * image.height <= self.max_pixels)


def _is_whole(data: bytes, mime_type: str) -> bool:
    """Whether an image can be decoded to its end. Without Pillow, only a missing end that the format shows is noticed."""
    if mime_type == 'image/png' and not (b'IDAT' in data and _PNG_END in data):
        return False
    if mime_type == 'image/jpeg' and b'\xff\xd9' not in data[data.find(b'\xff\xda'):]:
        return False
    if mime_type == 'image/webp' and int.from_bytes(data[4:8], 'little') + 8 > len(data):
        return False
    try:
        from PIL import Image
    except ImportError:
        return True
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            with Image.open(io.BytesIO(data)) as image:
                image.load()
    except Exception:  # Pillow raises many kinds of error on a damaged image
        return False
    return True


# Placing parts

MediaPart = nt.ImagePart | nt.AudioPart | nt.FilePart | nt.ResourcePart


@dataclass(frozen=True)
class Placed:
    """Where one part went: a stored file (`media`, `path`), or `text` that stands in its place."""
    media: proto.Message | None = None
    path: str | None = None
    text: str = ''

    @property
    def uri(self) -> str | None:
        return self.media.get('uri') if self.media else None


class MediaStore:
    """The media files of one new conversation. `lose` is told, in a line, of everything that couldn't be kept."""

    def __init__(self, native_id: str, home: str | Path, lose: Callable[[str], None], limits: Limits = Limits()):
        self.files: dict[str, bytes] = {}
        self._whole: dict[bytes, bool] = {}
        self._folder = PurePosixPath('brain', native_id, '.system_generated', 'media')
        self._home = Path(home).absolute()
        self._lose = lose
        self._limits = limits

    def place(self, part: MediaPart, *, native: bool = False) -> Placed:
        """Store one part. `native` is media that Antigravity stored itself, which keeps a GIF as it is."""
        name = getattr(part, 'name', None) or getattr(part, 'file_id', None)
        label = part.path or name or getattr(part, 'uri', None) or 'an attachment'
        if not part.data:
            self._lose(f'media that could not be loaded: {label}')
            return Placed(text=fmt.missing_media_note(part.path, name))
        data, info = part.data, nt.probe_image(part.data)
        mime_type = _mime_type(part, info)
        if self._damaged(data, mime_type, info):
            self._lose(f'a damaged image ({mime_type}): {label}')
            return Placed(text=fmt.missing_media_note(part.path, name))
        if mime_type.startswith('text/') or mime_type == 'application/json':
            try:
                return Placed(text=data.decode())
            except UnicodeDecodeError:
                pass
        if not mime_type.startswith(_FAMILIES) and mime_type not in _DOCUMENTS:
            self._lose(f'{mime_type} media, which Antigravity does not take: {label}')
            return Placed(text=fmt.unsupported_media_note(mime_type, part.path, name))
        if not info and mime_type.startswith('image/'):  # BMP and TIFF, whose size only Pillow reads
            info = nt.probe_image(data, allow_pillow=True, max_source_pixels=None)
        if info:
            fitted = self._fit(data, info, label, native)
        else:
            limit = MAX_VIDEO_BYTES if mime_type.startswith('video/') else self._limits.max_bytes
            fitted = (data, mime_type) if len(data) <= limit else None
        if fitted is None:
            self._lose(f'media over Antigravity\'s size limit ({len(data):,} bytes): {label}')
            return Placed(text=_oversized_note(len(data), part.path, name))
        data, mime_type = fitted
        return self._store(data, mime_type, part.path, name)

    def _damaged(self, data: bytes, mime_type: str, info: nt.ImageProbe | None) -> bool:
        if mime_type not in _MEASURED and mime_type not in _MAGIC:
            return False
        if not info if mime_type in _MEASURED else not data.startswith(_MAGIC[mime_type]):
            return True
        if mime_type in ('image/bmp', 'image/x-icon') or info and info.width * info.height > self._limits.max_pixels:
            return False  # one with too many pixels is refused for that
        key = hashlib.sha256(data).digest()
        if key not in self._whole:  # an image is often in a transcript more than once
            self._whole[key] = _is_whole(data, mime_type)
        return not self._whole[key]

    def _fit(self, data: bytes, image: nt.ImageProbe, label: str, native: bool) -> tuple[bytes, str] | None:
        """The image and its type, made to fit the limits. One that does is left alone, however it is turned."""
        limits = self._limits
        fits = limits.allow(data, image)
        if fits and (native or image.mime_type != 'image/gif'):
            return data, image.mime_type
        # A JPEG has a white ground, on which a see-through image's light parts would be lost.
        kinds = ('image/png', 'image/webp') if image.has_alpha else ('image/png', 'image/jpeg', 'image/webp')

        def make(side: int, kinds: tuple[str, ...]) -> nt.ImageFitResult:
            return nt.fit_image(
                data, max_bytes=limits.max_bytes, max_side=side, max_pixels=limits.max_pixels, allowed_mimes=kinds,
                convert_gif_to_png=not native, max_source_pixels=None)
        side = min(limits.max_side, max(image.width, image.height))
        made = make(side, kinds)
        while made.error == 'too_large' and side > 1:
            # The helper gives up at a quarter of the size it starts from, or at 16 pixels. A PNG is the smallest there.
            side = side // 4 if side > 64 else min(side, 16) - 1
            made = make(side, kinds if side > 16 else ('image/png',))
        if not made.ok:
            return (data, image.mime_type) if fits else None
        if fits and (made.mime_type, made.width, made.height) == ('image/png', image.width, image.height):
            self._lose(f'a GIF was written as a PNG of its first frame: {label}')
        else:
            self._lose(f'an image was made smaller, from {image.width} x {image.height} and {len(data):,} bytes to '
                       f'{made.width} x {made.height} and {len(made.data):,} bytes: {label}')
        return made.data, made.mime_type

    def _store(self, data: bytes, mime_type: str, path: str | None, name: str | None) -> Placed:
        suffix = _SUFFIXES.get(mime_type) or mimetypes.guess_extension(mime_type) or ''
        key = (self._folder / f'media_{hashlib.sha256(data).hexdigest()}{suffix}').as_posix()
        self.files[key] = data
        stored = self._home / key
        shown = name or (PurePosixPath(path).name if path else None)
        return Placed(proto.Media.build(mime_type=mime_type, uri=stored.as_uri(), display_name=shown), str(stored))


def _mime_type(part: MediaPart, info: nt.ImageProbe | None) -> str:
    """The part's type. An image's own header is believed over what its source said."""
    if info:
        return info.mime_type
    named = part.mime_type or mimetypes.guess_type(part.path or getattr(part, 'name', None) or '')[0]
    if named:
        named = named.partition(';')[0].strip().lower()
        return _ALIASES.get(named, named)
    return 'application/pdf' if part.data.startswith(b'%PDF-') else 'application/octet-stream'


def _oversized_note(size: int, path: str | None, name: str | None) -> str:
    """Antigravity refuses such a file when it is attached, so it has no note of its own for one."""
    label = f' {fmt.go_quote(path)}' if path else f' (uploaded as {fmt.go_quote(name)})' if name else ''
    ending = '; read it from that path if needed' if path else ''
    return f'[file{label} was omitted because its size, {size:,} bytes, is over the limit{ending}]'
