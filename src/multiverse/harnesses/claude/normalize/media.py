"""Claude's content, a text or a list of blocks, as normalized parts and back.

Claude takes text, four kinds of image, PDFs and plain text files. Anything else is replaced in its place by a short
note that says what was there. What an image can do to a stored session was tried on 2.1.346: one that the API refuses
is removed by Claude itself, with a note, and the conversation goes on. But one over LARGEST stops the session before
anything is sent, on every turn. So another harness's image is made to fit first, as Claude does with one it is given.
"""
import base64
import binascii

from ....normalized_transcript import (
    FilePart, ImagePart, OpaquePayload, ResourceLinkPart, ResourcePart, TextPart, fit_image)

BLOCK = 'claude-block'  # the payload of a block we have no part for
IMAGES = frozenset(('image/png', 'image/jpeg', 'image/gif', 'image/webp'))
LOSSY = ('image/jpeg', 'image/webp')  # encoding an image again as one of these costs detail
PDF = 'application/pdf'
_STARTS = ((b'\x89PNG', 'image/png'), (b'\xff\xd8\xff', 'image/jpeg'), (b'GIF8', 'image/gif'), (b'%PDF-', PDF))
LARGEST = 5 * 1024 * 1024  # characters of an image in base64
LONGEST_SIDE = 2000  # pixels of an image that Claude is given
_PRIVATE = 'content that only its own harness can read'
_NAMES = {'image': 'Image', 'audio': 'Audio', 'file': 'File', 'resource': 'Resource'}


def to_parts(content):
    """The parts of a text or a list of blocks."""
    if isinstance(content, str):
        return (TextPart(text=content),) if content else ()
    return tuple(_part(block) for block in content or ())


def to_content(parts, ctx):
    """The parts as Claude stores them: a single text as a string, no parts as '', and otherwise a list of blocks."""
    return joined(to_blocks(parts, ctx))


def to_blocks(parts, ctx):
    return [block for part in parts if (block := _block(part, ctx)) is not None]


def joined(blocks):
    """Blocks as Claude stores them: a single text as a string, none as ''."""
    if not blocks:
        return ''
    return blocks[0]['text'] if len(blocks) == 1 and isinstance(blocks[0].get('text'), str) else blocks


def to_texts(parts, ctx, place="an assistant's message"):
    """The parts as texts, for a place that holds nothing else."""
    texts = []
    for part in parts:
        if isinstance(part, TextPart):
            texts.append(part.text)
        elif isinstance(part, OpaquePayload):
            ctx.lost(_PRIVATE)
        else:
            texts.append(_without_bytes(part) or _note(part, f"{place} can't hold it", ctx))
    return texts


def _part(block):
    kind, source = (block.get('type'), block.get('source')) if isinstance(block, dict) else (None, None)
    if kind == 'text' and isinstance(block.get('text'), str):
        return TextPart(text=block['text'])
    if kind in ('image', 'document') and isinstance(source, dict) and all(
            isinstance(each, str | None) for each in (source.get('media_type'), block.get('title'))):
        if source.get('type') == 'base64' and (data := _bytes(source.get('data'))) is not None:
            if kind == 'image':
                return ImagePart(mime_type=source.get('media_type'), data=data)
            return FilePart(mime_type=source.get('media_type'), data=data, name=block.get('title'))
        if kind == 'document' and source.get('type') == 'text' and isinstance(source.get('data'), str):
            return FilePart(mime_type='text/plain', data=source['data'].encode(), name=block.get('title'))
    return OpaquePayload.from_json(block, format=BLOCK, harness='claude')


def _bytes(text):
    """The bytes of `text`, or None unless they give the same text again."""
    try:
        data = base64.b64decode(text, validate=True)
    except (TypeError, ValueError, binascii.Error):
        return None
    return data if base64.b64encode(data).decode() == text else None


def _block(part, ctx):
    """One part as a block, or None for one that nothing can be said of."""
    if isinstance(part, TextPart):
        return _text(part.text)
    if isinstance(part, OpaquePayload):
        block = part.to_json() if part.harness == 'claude' and part.format == BLOCK else None
        if not isinstance(block, dict) or not isinstance(block.get('type'), str):
            ctx.lost(_PRIVATE)
            return None
        return block
    if (text := _without_bytes(part)) is not None:
        return _text(text)
    if part.data is None:
        outside = getattr(part, 'file_id', None) is not None
        return _text(_note(part, 'it is kept outside the transcript' if outside else 'its file is gone', ctx))
    kind, found = (part.mime_type or '').partition(';')[0].strip().lower(), _sniffed(part.data)
    if found and (ctx.harness != 'claude' or kind not in IMAGES and kind != PDF):
        kind = found  # another harness can name a type wrong, and the API refuses an image that isn't what it's called
    if kind in IMAGES or kind.startswith('image/'):
        return _image(part, kind, ctx)
    name = {'title': part.name} if getattr(part, 'name', None) else {}
    if kind == PDF:
        data = base64.b64encode(part.data).decode()
        return {'type': 'document', 'source': {'type': 'base64', 'media_type': PDF, 'data': data}, **name}
    if kind and kind.startswith('text/'):
        try:
            text = part.data.decode()
        except UnicodeDecodeError:
            return _text(_note(part, "it isn't readable as text", ctx))
        return {'type': 'document', 'source': {'type': 'text', 'media_type': 'text/plain', 'data': text}, **name}
    return _text(_note(part, f"Claude doesn't take {kind or 'this kind'}", ctx))


def _image(part, kind, ctx):
    """An image within Claude's limits. Claude's own was made to fit before it was stored."""
    data, largest = part.data, LARGEST // 4 * 3
    if ctx.harness != 'claude' or len(data) > largest:
        fitted = fit_image(data, allowed_mimes=tuple(sorted(IMAGES)), max_side=LONGEST_SIDE, max_bytes=largest)
        if fitted.ok:
            data, kind = fitted.data, fitted.mime_type
            if fitted.changed and fitted.animated:
                ctx.lost('the motion of an animated image')
            resized = (fitted.width, fitted.height) != (fitted.original_width, fitted.original_height)
            if resized or fitted.changed and kind in LOSSY:
                ctx.lost('detail of an image that was changed to fit Claude')
        elif fitted.error == 'invalid_image':
            return _text(_note(part, "it can't be read as an image", ctx))
        elif kind not in IMAGES or len(data) > largest:  # it needs a change that can't be made here
            why = 'it is too large for Claude' if kind in IMAGES else f"Claude doesn't take {kind}"
            return _text(_note(part, why, ctx))
    return {'type': 'image', 'source': {'type': 'base64', 'media_type': kind, 'data': base64.b64encode(data).decode()}}


def _without_bytes(part):
    """What a part says in words alone, or None for one that is about its bytes."""
    if isinstance(part, ResourceLinkPart):
        described = f' ({part.description})' if part.description else ''
        return f'[Resource link: {part.name or part.uri}] {part.uri}{described}'
    if isinstance(part, ResourcePart) and part.text is not None:
        return f'[Resource at {part.uri}] {part.text}'
    return None


def _note(part, why, ctx):
    """The note in place of a part that is left out. The loss names no file, so that many of a kind make one line."""
    name = _NAMES[part.kind]
    where = part.path or getattr(part, 'uri', None) or getattr(part, 'name', None) or getattr(part, 'file_id', None)
    ctx.lost(f'{name.lower()} left out: {why}')
    return f"[{name} left out: {why}{f'. It was {where}' if where else ''}]"


def _text(text):
    return {'type': 'text', 'text': text}


def _sniffed(data):
    for start, kind in _STARTS:
        if data.startswith(start):
            return kind
    return 'image/webp' if data[:4] == b'RIFF' and data[8:12] == b'WEBP' else None
