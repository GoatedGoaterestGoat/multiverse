"""Codex input_image and input_audio blocks, shared by prompts and tool outputs."""
import base64
import json
import math
import re

from multiverse import normalized_transcript as n

from .. import models

AUDIO_LIMIT = 50 * 1024 * 1024
AUDIO_TYPES = frozenset(('audio/wav', 'audio/mpeg', 'audio/mp4', 'audio/webm', 'audio/ogg'))
IMAGE_TYPES = frozenset(('image/png', 'image/jpeg', 'image/webp', 'image/gif'))
PASSTHROUGH_IMAGE_TYPES = frozenset(('image/png', 'image/jpeg', 'image/webp'))
ENCRYPTED_CONTENT_FORMAT = 'codex-encrypted-content-v1'
OPAQUE_PART_FORMAT = 'codex-content-part-v1'
_AUDIO_ALIASES = {
    'audio/wav': 'audio/wav',
    'audio/x-wav': 'audio/wav',
    'audio/wave': 'audio/wav',
    'audio/vnd.wave': 'audio/wav',
    'audio/mpeg': 'audio/mpeg',
    'audio/mp3': 'audio/mpeg',
    'audio/mp4': 'audio/mp4',
    'audio/m4a': 'audio/mp4',
    'audio/x-m4a': 'audio/mp4',
    'audio/webm': 'audio/webm',
    'audio/ogg': 'audio/ogg',
}
_VALID_DETAILS = frozenset(('auto', 'low', 'high', 'original'))
_VALID_MESSAGE_CONTENT_TYPES = frozenset(('input_text', 'input_image', 'input_audio', 'output_text'))
_VALID_TOOL_OUTPUT_TYPES = frozenset(('input_text', 'input_image', 'input_audio', 'encrypted_content'))
_URL_KEYS = {'input_image': 'image_url', 'input_audio': 'audio_url'}
_LOCAL_LABEL = re.compile(r'<(image|audio) name=\[(Image|Audio) #([0-9]+)\](?: path="(.*)")?>', re.DOTALL)
_INLINE_MARKER = re.compile(r'\[(Image|Audio) #([0-9]+)\]')
_UNAVAILABLE_OPAQUE = 'Result lost in transcript; call the tool again if you need it.'


# Codex 0.180.0 image_envelope.rs binds references only to UNAVAILABLE_DATA_URL
# or its bare base64 payload. A stale pointer must not replace real inline bytes.
_FALLBACK_PNG = (
    'iVBORw0KGgoAAAANSUhEUgAAAHgAAAAYAQAAAAAZ6wQlAAAAiElEQVR42r2QKw7CQBiEv/2rScDVsSeAHoEbcBdM7Q'
    'bB4zYcoQ5biaxAYBqWYEjIMojyPACMmsk3YjJOfMn4d749nJrYfHL37K/3K18Ox9s0SwGD0eVYMw1RPU0wIMczXxYZ'
    'HWdHJIXNlazCgD4xOrxBlw+DwmtRt+dTBZJU6iUDyN/73I//uQNz3zV8D3vRdAAAAABJRU5ErkJggg=='
)
_FALLBACK_URL = 'data:image/png;base64,' + _FALLBACK_PNG
_MIME_TOKEN = r'[A-Za-z0-9.+-]+'
_IMAGE_PREFIX = re.compile(rf'data:image/{_MIME_TOKEN}(?:;{_MIME_TOKEN}={_MIME_TOKEN})*;base64,')


class ExternalImage(str):
    """A private marker that follows the image through tool and display joins."""

    def report(self, ctx):
        ctx.lost.append(f'Missing Codex image stored outside the rollout ({self})')

    def part(self, ctx, path):
        self.report(ctx)
        return n.ImagePart(missing=True, path=path)


def mark_external_images(row):
    """Mark typed slots on a freshly decoded rollout body, before dropping its envelope."""
    images = row.get('images') if row else None
    if not isinstance(images, list) or not images or 'ordinal' not in row:
        return row
    # Only follow paths we generate for known image fields. Never walk an
    # arbitrary pointer supplied by the file into message text or arguments.
    slots = {}

    def slot(obj, field, path):
        fallback = _FALLBACK_PNG if field == 'result' else _FALLBACK_URL
        if obj.get(field) == fallback:
            slots[f'{path}/{field}'] = obj, field

    def visit(item, path):
        if not isinstance(item, dict):
            return
        kind = item.get('type')
        if kind in ('image_generation_call', 'ImageGeneration', 'image_generation_end') or (
                kind == 'Extension' and item.get('kind') == 'image_gen.generation'):
            slot(item, 'result', path)
        elif kind == 'message' and item.get('role') == 'user':
            blocks(item, 'content', path)
        elif kind in ('function_call_output', 'custom_tool_call_output', 'FunctionCallOutput'):
            blocks(item, 'output', path)

    def blocks(item, field, path):
        parts = item.get(field)
        if isinstance(parts, list):
            for i, block in enumerate(parts):
                if isinstance(block, dict) and block.get('type') == 'input_image':
                    slot(block, 'image_url', f'{path}/{field}/{i}')

    payload = row.get('payload')
    if isinstance(payload, dict):
        if row.get('type') == 'compacted' and isinstance(payload.get('replacement_history'), list):
            for i, item in enumerate(payload['replacement_history']):
                visit(item, f'/payload/replacement_history/{i}')
        elif row.get('type') == 'event_msg' and payload.get('type') in ('item_started', 'item_completed'):
            visit(payload.get('item'), '/payload/item')
        elif row.get('type') in ('response_item', 'event_msg'):
            visit(payload, '/payload')

    # An optional replay original can be external even when the prepared
    # image is inline. Codex drops unavailable originals on hydration.
    originals = []

    def replay(meta, path):
        sources = meta.get('image_replay_sources') if isinstance(meta, dict) else None
        if isinstance(sources, list):
            originals.append(sources)
            for i, source in enumerate(sources):
                if isinstance(source, dict):
                    slot(source, 'original_data_url', f'{path}/image_replay_sources/{i}')

    if row.get('type') == 'response_item':
        replay(row.get('metadata'), '/metadata')
    elif row.get('type') == 'compacted' and isinstance(payload, dict):
        annotations = payload.get('replacement_history_metadata')
        if isinstance(annotations, list):
            for i, meta in enumerate(annotations):
                replay(meta, f'/payload/replacement_history_metadata/{i}')

    for ref in images:
        if not isinstance(ref, dict) or not isinstance(pointer := ref.get('pointer'), str) or pointer not in slots:
            continue
        obj, field = slots[pointer]
        prefix, digest = ref.get('prefix'), ref.get('digest')
        if not isinstance(prefix, str) or not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest):
            continue
        if field == 'original_data_url':
            if prefix == 'data:application/octet-stream;base64,':
                obj[field] = ExternalImage('')
            continue
        if not (_IMAGE_PREFIX.fullmatch(prefix) if field == 'image_url' else prefix == ''):
            continue
        info = f'digest {digest[:12]}...'
        dims = ref.get('dimensions')
        if isinstance(dims, list) and len(dims) == 2 and all(type(x) is int and 0 < x < 2**32 for x in dims):
            info += f', {dims[0]}x{dims[1]}'
        obj[field] = ExternalImage(info)
    for sources in originals:
        sources[:] = [s for s in sources if not isinstance(s, dict)
                      or not isinstance(s.get('original_data_url'), ExternalImage)]
    return row


def inline_data(part):
    """Return (media type, bytes) or None for an attachment-store reference.

    Never dereference a file ID, an untrusted URL or a label's original path.
    """
    field = _URL_KEYS[part['type']]
    url = part.get(field)
    if url is None and isinstance(part.get('file_id'), str):
        return None
    if not isinstance(url, str) or url[:5].lower() != 'data:':
        raise ValueError('Expected an inline Codex media data URL')
    header, comma, encoded = url.partition(',')
    media_type, *parameters = header[5:].lower().split(';')
    if not comma or 'base64' not in parameters:
        raise ValueError('Expected base64-encoded Codex media')
    return media_type, base64.b64decode(encoded, validate=True)


def inline_part(media_type, data, *, detail=None):
    """Encode prepared bytes. Image conversion and target policy precede this step."""
    if media_type in IMAGE_TYPES:
        part = {'type': 'input_image'}
        if detail is not None:
            part['detail'] = detail
    elif media_type in AUDIO_TYPES:
        if len(data) > AUDIO_LIMIT:
            raise ValueError('Codex audio exceeds the 50 MiB limit')
        part = {'type': 'input_audio'}
    else:
        raise ValueError('Unsupported Codex input media type')
    part[_URL_KEYS[part['type']]] = f'data:{media_type};base64,' + base64.b64encode(data).decode('ascii')
    return part


def omission_text(media_type, *, path=None, missing=False):
    """Native unavailable-file and unsupported-input notices with the original path when known."""
    if media_type.startswith('image/'):
        text = '[image unavailable]' if missing else 'image content omitted because you do not support image input'
    elif media_type.startswith('audio/'):
        text = ('audio content omitted because its file is unavailable' if missing
                else 'audio content omitted because you do not support audio input')
    else:
        text = '[file unavailable]' if missing else f'[unsupported file type: {media_type}]'
    return text if path is None else f'{text} ({path})'


def image_dimensions(width, height, *, original=False):
    """Mirror codex-utils-image's edge limit followed by its 32-pixel patch budget."""
    if width < 1 or height < 1:
        raise ValueError('Expected positive image dimensions')
    edge, budget = (6000, 10000) if original else (2048, 2500)
    if max(width, height) > edge:
        scale = edge / max(width, height)
        # Rust rounds positive half-integers up.
        width = max(1, math.floor(width * scale + 0.5))
        height = max(1, math.floor(height * scale + 0.5))
    if ((width + 31) // 32) * ((height + 31) // 32) <= budget:
        return width, height
    scale = math.sqrt(32 * 32 * budget / width / height)
    wide, high = width * scale / 32, height * scale / 32
    scale *= min(math.floor(wide) / wide, math.floor(high) / high)
    return max(1, math.floor(width * scale)), max(1, math.floor(height * scale))


def _label(part, kind):
    if part.get('type') != 'input_text':
        return False, None, None
    text = part.get('text')
    if text == f'<{kind}>':
        return True, None, None
    match = _LOCAL_LABEL.fullmatch(text) if isinstance(text, str) else None
    if match and match[1] == kind and match[2] == kind.title():
        return True, match[4], int(match[3])
    return False, None, None


def _labeled_prompt_parts(content):
    index = 0
    while index < len(content):
        part = content[index]
        path = None
        number = None
        if isinstance(part, dict) and part.get('type') == 'input_text' and index + 1 < len(content):
            following = content[index + 1]
            if isinstance(following, dict) and following.get('type') in _URL_KEYS:
                matched, path, number = _label(part, following['type'].removeprefix('input_'))
                if matched:
                    index += 1
                    part = following
        yield index, part, path, number
        index += 1
        if isinstance(part, dict) and part.get('type') in _URL_KEYS and index < len(content):
            following = content[index]
            tag = part['type'].removeprefix('input_')
            if isinstance(following, dict) and following.get('type') == 'input_text' and following.get('text') == f'</{tag}>':
                index += 1


def prompt_parts(content):
    """Yield (original index, native part, local path) without adjacent media labels.

    The index still addresses the original per-part metadata. Free text between
    attachments, including unmatched or embedded marker text, stays verbatim.
    """
    for index, part, path, _ in _labeled_prompt_parts(content):
        yield index, part, path


def prompt_content(parts):
    """Render (native part, optional local path) pairs as Codex user content."""
    content = []
    numbers = {'input_image': 0, 'input_audio': 0}
    for part, path in parts:
        kind = part['type']
        if kind not in numbers:
            content.append(part)
            continue
        numbers[kind] += 1
        if path is None:
            content.append(part)
            continue
        tag = kind.removeprefix('input_')
        label = f'<{tag} name=[{tag.title()} #{numbers[kind]}] path="{path}">'
        content.append({'type': 'input_text', 'text': label})
        content.append(part)
        content.append({'type': 'input_text', 'text': f'</{tag}>'})
    return content


def canonical_audio_mime(media_type):
    """Map Codex audio MIME aliases to the five canonical audio types."""
    if not isinstance(media_type, str):
        return None
    return _AUDIO_ALIASES.get(media_type.strip().lower())


def probe_image(data):
    """Return (mime_type, width, height) from PNG, JPEG, WebP or GIF headers without external codecs."""
    probe = n.probe_image(data, allow_pillow=False)
    return (probe.mime_type, probe.width, probe.height) if probe is not None else None


def model_inputs(ctx):
    """Resolve input modalities for ctx's target model, defaulting to text and image."""
    model_id = ctx.target.model if ctx.target is not None else ctx.model
    if model_id:
        for item in models.table()['models']:
            if item['id'] == model_id:
                return frozenset(item.get('inputs', ('text', 'image')))
    return frozenset(('text', 'image'))


def _normalize_detail(detail, lost):
    if detail is None or detail in _VALID_DETAILS:
        return detail
    if lost is not None:
        lost.append(f'Dropped unsupported Codex image detail {detail!r}')
    return None


def _location(path):
    return f' ({path})' if path else ''


def prepare_image(data, mime_type=None, *, detail=None, path=None, lost=None):
    """Prepare image bytes for Codex, matching its dimension limits and GIF-to-PNG policy.

    Delegates probing, resizing and encoding to multiverse.normalized_transcript.fit_image
    while preserving Codex's own image_dimensions limits and target loss reporting.
    Returns (mime_type, bytes, effective_detail) or None when the image must be omitted.
    """
    effective_detail = _normalize_detail(detail, lost)
    original = effective_detail == 'original'
    result = n.fit_image(
        data,
        allowed_mimes=('image/png', 'image/jpeg', 'image/webp'),
        size_fn=lambda width, height: image_dimensions(width, height, original=original),
        convert_gif_to_png=True,
        flatten_animated=True,
        auto_orient=False,
        preserve_exif=True,
        preserve_rgb_icc=True,
        resample='bilinear',
        jpeg_quality=85,
        webp_lossless=True,
    )
    if result.ok:
        if lost is not None:
            resized = (
                result.original_width is not None and result.original_height is not None
                and (result.width, result.height) != (result.original_width, result.original_height)
            )
            flattened = bool(result.animated and result.changed)
            if resized:
                lost.append(
                    f'Resized image{_location(path)} from {result.original_width}x{result.original_height} '
                    f'to {result.width}x{result.height} for Codex'
                )
            if flattened:
                lost.append(f'Converted animated image{_location(path)} to static {result.mime_type} for Codex')
            if result.changed and result.data != data and not resized and not flattened:
                lost.append(f'Re-encoded image{_location(path)} as {result.mime_type} for Codex')
        return result.mime_type, result.data, effective_detail

    if lost is not None:
        if result.error == 'unavailable':
            probed = n.probe_image(data, allow_pillow=False)
            if probed is not None:
                if probed.mime_type == 'image/gif':
                    lost.append(f'Omitted GIF image{_location(path)} because Pillow is not installed to convert it to PNG')
                elif probed.animated:
                    lost.append(f'Omitted animated image{_location(path)} because Pillow is not installed to extract a frame')
                else:
                    target_w, target_h = image_dimensions(probed.width, probed.height, original=original)
                    lost.append(
                        f'Omitted image{_location(path)} ({probed.width}x{probed.height}) exceeding Codex limit '
                        f'{target_w}x{target_h} because Pillow is not installed'
                    )
            else:
                kind = mime_type or 'image/unknown'
                lost.append(f'Omitted image{_location(path)} ({kind}) because it could not be verified without Pillow')
        else:
            reason = result.reason or 'it could not be processed for Codex'
            lost.append(f'Omitted image{_location(path)} because {reason}')
    return None


def _inline_matched_markers(items):
    """Place stored images/audio at matched [Image #N]/[Audio #N] positions inside text parts."""
    counters = {'Image': 0, 'Audio': 0}
    by_key = {}
    slot_keys = {}
    for slot, (part, explicit_num) in enumerate(items):
        if isinstance(part, n.ImagePart):
            counters['Image'] += 1
            key = ('Image', explicit_num if explicit_num is not None else counters['Image'])
            if key not in by_key:
                by_key[key] = (slot, part)
                slot_keys[slot] = key
        elif isinstance(part, n.AudioPart):
            counters['Audio'] += 1
            key = ('Audio', explicit_num if explicit_num is not None else counters['Audio'])
            if key not in by_key:
                by_key[key] = (slot, part)
                slot_keys[slot] = key
    if not by_key:
        return tuple(part for part, _ in items)

    consumed_slots = set()
    expanded = []
    for slot, (part, _) in enumerate(items):
        if not isinstance(part, n.TextPart):
            expanded.append((slot, part))
            continue
        text = part.text
        pieces = []
        cursor = 0
        matched_any = False
        for match in _INLINE_MARKER.finditer(text):
            key = (match[1], int(match[2]))
            target = by_key.get(key)
            if target is None or target[0] in consumed_slots:
                continue
            matched_any = True
            consumed_slots.add(target[0])
            if match.start() > cursor:
                pieces.append(n.TextPart(text=text[cursor:match.start()]))
            pieces.append(target[1])
            cursor = match.end()
        if not matched_any:
            expanded.append((slot, part))
        else:
            if cursor < len(text):
                pieces.append(n.TextPart(text=text[cursor:]))
            for piece in pieces:
                expanded.append((None, piece))

    return tuple(part for slot, part in expanded if slot is None or slot not in consumed_slots)


def read_parts(content, *, ctx, split_markers=False) -> tuple[n.Part, ...]:
    """Read Codex message or tool-output content into typed normalized parts."""
    if content is None:
        return ()
    if isinstance(content, str):
        return (n.TextPart(text=content),) if content else ()
    if not isinstance(content, (list, tuple)):
        ctx.lost.append('Omitted unreadable Codex content payload')
        return ()

    items = []
    for _, block, path, number in _labeled_prompt_parts(content):
        if not isinstance(block, dict):
            ctx.lost.append('Omitted non-object Codex content block')
            continue
        kind = block.get('type')
        if kind in ('input_text', 'output_text'):
            text = block.get('text')
            if isinstance(text, str):
                items.append((n.TextPart(text=text), None))
            else:
                ctx.lost.append('Omitted Codex text block without string text')
        elif kind == 'input_image':
            detail = block.get('detail') if isinstance(block.get('detail'), str) else None
            if isinstance(block.get('image_url'), ExternalImage):
                items.append((block['image_url'].part(ctx, path), number))
            elif block.get('image_url') is None and isinstance(block.get('file_id'), str):
                items.append((n.ImagePart(file_id=block['file_id'], path=path, detail=detail), number))
            else:
                try:
                    media_type, raw = inline_data(block)
                except ValueError:
                    ctx.lost.append(f'Omitted unreadable Codex image reference{_location(path)}')
                    items.append((n.ImagePart(path=path, missing=True, detail=detail), number))
                else:
                    items.append((n.ImagePart(mime_type=media_type, data=raw, path=path, detail=detail,
                                              size_bytes=len(raw)), number))
        elif kind == 'input_audio':
            if block.get('audio_url') is None and isinstance(block.get('file_id'), str):
                items.append((n.AudioPart(file_id=block['file_id'], path=path), number))
            else:
                try:
                    media_type, raw = inline_data(block)
                except ValueError:
                    ctx.lost.append(f'Omitted unreadable Codex audio reference{_location(path)}')
                    items.append((n.AudioPart(path=path, missing=True), number))
                else:
                    items.append((n.AudioPart(mime_type=media_type, data=raw, path=path, size_bytes=len(raw)), number))
        elif kind == 'encrypted_content':
            ciphertext = block.get('encrypted_content')
            if isinstance(ciphertext, str):
                items.append((ctx.opaque(ENCRYPTED_CONTENT_FORMAT, {'encrypted_content': ciphertext}), None))
            else:
                ctx.lost.append('Omitted malformed Codex encrypted_content block')
        else:
            ctx.lost.append(f'Preserved unrecognized Codex content block {kind!r} as opaque payload')
            items.append((ctx.opaque(OPAQUE_PART_FORMAT, block), None))
    if split_markers:
        return _inline_matched_markers(items)
    return tuple(part for part, _ in items)


def write_parts(parts, *, ctx, tagged=False, allow_media=True, allow_encrypted=True) -> list[dict]:
    """Write normalized parts into Codex native input blocks for prompts or tool outputs."""
    inputs = model_inputs(ctx)
    model_id = ctx.target.model if ctx.target is not None else ctx.model
    rendered = []
    for part in parts:
        if isinstance(part, n.TextPart):
            rendered.append(({'type': 'input_text', 'text': part.text}, None))
        elif isinstance(part, n.ImagePart):
            mime = part.mime_type or 'image/png'
            if not allow_media:
                ctx.lost.append(f'Omitted image{_location(part.path)} because Codex assistant messages only accept text')
                rendered.append(({'type': 'input_text', 'text': omission_text(mime, path=part.path, missing=part.missing)}, None))
            elif 'image' not in inputs:
                ctx.lost.append(f'Omitted image{_location(part.path)} because target model {model_id or "unknown"} does not accept image input')
                rendered.append(({'type': 'input_text', 'text': omission_text(mime, path=part.path, missing=False)}, None))
            elif part.missing or (part.data is None and not part.file_id):
                ctx.lost.append(f'Omitted unavailable image{_location(part.path)}')
                rendered.append(({'type': 'input_text', 'text': omission_text(mime, path=part.path, missing=True)}, None))
            elif part.data is None:
                if not ctx.allows_file_id():
                    ctx.lost.append(
                        f'Omitted foreign image reference{_location(part.path)} '
                        f'because Codex cannot resolve non-Codex file IDs'
                    )
                    rendered.append(({'type': 'input_text', 'text': omission_text(mime, path=part.path, missing=True)}, None))
                else:
                    detail = _normalize_detail(part.detail, ctx.lost)
                    block = {'type': 'input_image', 'file_id': part.file_id}
                    if detail is not None:
                        block['detail'] = detail
                    rendered.append((block, part.path))
            else:
                prepared = prepare_image(part.data, part.mime_type, detail=part.detail, path=part.path, lost=ctx.lost)
                if prepared is None:
                    rendered.append(({'type': 'input_text', 'text': omission_text(mime, path=part.path, missing=False)}, None))
                else:
                    out_mime, out_bytes, out_detail = prepared
                    rendered.append((inline_part(out_mime, out_bytes, detail=out_detail), part.path))
        elif isinstance(part, n.AudioPart):
            mime = part.mime_type or 'audio/wav'
            if not allow_media:
                ctx.lost.append(f'Omitted audio{_location(part.path)} because Codex assistant messages only accept text')
                rendered.append(({'type': 'input_text', 'text': omission_text(mime, path=part.path, missing=part.missing)}, None))
            elif 'audio' not in inputs:
                ctx.lost.append(f'Omitted audio{_location(part.path)} because target model {model_id or "unknown"} does not accept audio input')
                rendered.append(({'type': 'input_text', 'text': omission_text(mime, path=part.path, missing=False)}, None))
            elif part.missing or (part.data is None and not part.file_id):
                ctx.lost.append(f'Omitted unavailable audio{_location(part.path)}')
                rendered.append(({'type': 'input_text', 'text': omission_text(mime, path=part.path, missing=True)}, None))
            elif part.data is None:
                if not ctx.allows_file_id():
                    ctx.lost.append(
                        f'Omitted foreign audio reference{_location(part.path)} '
                        f'because Codex cannot resolve non-Codex file IDs'
                    )
                    rendered.append(({'type': 'input_text', 'text': omission_text(mime, path=part.path, missing=True)}, None))
                else:
                    rendered.append(({'type': 'input_audio', 'file_id': part.file_id}, part.path))
            else:
                canonical = canonical_audio_mime(part.mime_type)
                if canonical is None:
                    ctx.lost.append(f'Omitted unsupported audio format {mime}{_location(part.path)} for Codex')
                    rendered.append(({'type': 'input_text', 'text': omission_text(mime, path=part.path, missing=False)}, None))
                elif not part.data or len(part.data) > AUDIO_LIMIT:
                    ctx.lost.append(f'Omitted audio{_location(part.path)} outside Codex size limits ({len(part.data)} bytes)')
                    rendered.append(({'type': 'input_text', 'text': omission_text(canonical, path=part.path, missing=False)}, None))
                else:
                    rendered.append((inline_part(canonical, part.data), part.path))
        elif isinstance(part, n.FilePart):
            mime = part.mime_type or 'application/octet-stream'
            label_path = part.path or part.name
            ctx.lost.append(f'Omitted unsupported file attachment {mime}{_location(label_path)} for Codex')
            rendered.append(({'type': 'input_text', 'text': omission_text(mime, path=label_path, missing=part.missing)}, None))
        elif isinstance(part, n.ResourcePart):
            if part.text is not None:
                resource = {'uri': part.uri, 'text': part.text}
                if part.mime_type is not None:
                    resource['mimeType'] = part.mime_type
                payload = json.dumps({'type': 'resource', 'resource': resource}, ensure_ascii=False, separators=(',', ':'))
                rendered.append(({'type': 'input_text', 'text': payload}, None))
            elif part.data is not None:
                resource = {'uri': part.uri, 'blob': base64.b64encode(part.data).decode('ascii')}
                if part.mime_type is not None:
                    resource['mimeType'] = part.mime_type
                payload = json.dumps({'type': 'resource', 'resource': resource}, ensure_ascii=False, separators=(',', ':'))
                rendered.append(({'type': 'input_text', 'text': payload}, None))
            else:
                ctx.lost.append(f'Omitted unavailable resource {part.uri} for Codex')
                rendered.append(({'type': 'input_text', 'text': omission_text(
                    part.mime_type or 'application/octet-stream', path=part.path or part.uri, missing=True)}, None))
        elif isinstance(part, n.ResourceLinkPart):
            link = {'type': 'resource_link', 'uri': part.uri}
            if part.name is not None:
                link['name'] = part.name
            if part.description is not None:
                link['description'] = part.description
            if part.mime_type is not None:
                link['mimeType'] = part.mime_type
            rendered.append(({'type': 'input_text', 'text': json.dumps(link, ensure_ascii=False, separators=(',', ':'))}, None))
        elif isinstance(part, n.OpaquePayload):
            restored = None
            if allow_encrypted and ctx.matches(part):
                try:
                    decoded = part.to_json()
                except (ValueError, UnicodeDecodeError):
                    decoded = None
                if (part.format == ENCRYPTED_CONTENT_FORMAT and isinstance(decoded, dict)
                        and isinstance(decoded.get('encrypted_content'), str)):
                    restored = {'type': 'encrypted_content', 'encrypted_content': decoded['encrypted_content']}
                elif (part.format == OPAQUE_PART_FORMAT and isinstance(decoded, dict)
                      and decoded.get('type') in _VALID_TOOL_OUTPUT_TYPES):
                    restored = decoded
            if restored is not None:
                rendered.append((restored, None))
            elif not allow_encrypted:
                ctx.lost.append('Omitted opaque content part because Codex messages only accept text, image and audio blocks')
                if allow_media:
                    rendered.append(({'type': 'input_text', 'text': _UNAVAILABLE_OPAQUE}, None))
            else:
                ctx.lost.append('Omitted encrypted or foreign opaque content part because target provenance did not match')
                rendered.append(({'type': 'input_text', 'text': _UNAVAILABLE_OPAQUE}, None))
        else:
            raise TypeError(f'Unsupported normalized part {type(part).__name__}')
    if tagged:
        return prompt_content(rendered)
    return [block for block, _ in rendered]
