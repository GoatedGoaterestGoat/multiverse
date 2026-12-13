"""Lossless JSON-safe plain-data codec for the normalized transcript schema."""
from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping as MappingABC
from dataclasses import MISSING, fields as dataclass_fields, is_dataclass
import math
from types import UnionType
from typing import Any, Literal, Union, get_args, get_origin, get_type_hints

from . import core, tools
from .core import (
    AudioPart,
    CATALOG_VERSION,
    ENTRY_BODY_TYPES,
    Entry,
    FilePart,
    ImagePart,
    NormalizedTranscript,
    OpaquePayload,
    Part,
    ResourceLinkPart,
    ResourcePart,
    SCHEMA_VERSION,
    TextPart,
    ToolCall,
    ToolResult,
    Turn,
)
from .tools import PatchAdd, PatchDelete, PatchOperation, PatchUpdate, TOOL_SPECS, tool_spec

PART_TYPES: dict[str, type] = {
    'text': TextPart,
    'image': ImagePart,
    'audio': AudioPart,
    'file': FilePart,
    'resource': ResourcePart,
    'resource_link': ResourceLinkPart,
    'opaque': OpaquePayload,
}

PATCH_OP_TYPES: dict[str, type] = {
    'add': PatchAdd,
    'delete': PatchDelete,
    'update': PatchUpdate,
}

_PART_CLASSES = frozenset(PART_TYPES.values())
_PATCH_OP_CLASSES = frozenset(PATCH_OP_TYPES.values())
_ENTRY_BODY_CLASSES = frozenset(ENTRY_BODY_TYPES.values())

_TYPE_NAMESPACE: dict[str, Any] = {
    **vars(core),
    **vars(tools),
}
_HINTS_CACHE: dict[type, dict[str, Any]] = {}


def _hints(cls: type) -> dict[str, Any]:
    hints = _HINTS_CACHE.get(cls)
    if hints is None:
        hints = get_type_hints(cls, globalns=_TYPE_NAMESPACE, localns=_TYPE_NAMESPACE)
        _HINTS_CACHE[cls] = hints
    return hints


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def _encode_bytes(value: Any, path: str) -> str:
    if not isinstance(value, bytes):
        raise TypeError(f'{path}: expected bytes, got {type(value).__name__}')
    return base64.b64encode(value).decode('ascii')


def _decode_bytes(value: Any, path: str) -> bytes:
    if not isinstance(value, str):
        raise ValueError(f'{path}: expected base64 string for bytes, got {type(value).__name__}')
    try:
        return base64.b64decode(value.encode('ascii'), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as error:
        raise ValueError(f'{path}: invalid base64 bytes: {error}') from None


def _clean_json(value: Any, path: str) -> Any:
    """Validate and deep-copy a JSON-safe value without stripping None or empty containers."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f'{path}: non-finite float is not JSON-safe')
        return value
    if isinstance(value, (list, tuple)):
        return [_clean_json(item, f'{path}[{i}]') for i, item in enumerate(value)]
    if isinstance(value, MappingABC):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f'{path}: JSON object keys must be strings, got {type(key).__name__}')
            result[key] = _clean_json(item, f'{path}.{key}')
        return result
    raise ValueError(f'{path}: value of type {type(value).__name__} is not JSON-safe')


def _literal_matches(value: Any, allowed: tuple[Any, ...]) -> bool:
    for item in allowed:
        if type(value) is type(item) and value == item:
            return True
    return False


def _strip_none(annotation: Any) -> tuple[Any, bool]:
    origin = get_origin(annotation)
    if origin in (Union, UnionType):
        members = get_args(annotation)
        if type(None) in members:
            rest = tuple(m for m in members if m is not type(None))
            if len(rest) == 1:
                return rest[0], True
            return Union[rest], True  # type: ignore[valid-type]
    return annotation, False


def _union_members(annotation: Any) -> tuple[Any, ...] | None:
    origin = get_origin(annotation)
    if origin in (Union, UnionType):
        return get_args(annotation)
    return None


def _encode_value(value: Any, annotation: Any, path: str) -> Any:
    inner, nullable = _strip_none(annotation)
    if value is None:
        if nullable or inner is Any:
            return None
        raise ValueError(f'{path}: None is not allowed')

    if inner is Any:
        return _clean_json(value, path)
    if inner is bytes:
        return _encode_bytes(value, path)
    if inner is bool:
        if not isinstance(value, bool):
            raise TypeError(f'{path}: expected bool, got {type(value).__name__}')
        return value
    if inner is int:
        if not _is_int(value):
            raise TypeError(f'{path}: expected int, got {type(value).__name__}')
        return value
    if inner is float:
        if not _is_number(value):
            raise TypeError(f'{path}: expected finite number, got {type(value).__name__}')
        return float(value) if isinstance(value, float) else value
    if inner is str:
        if not isinstance(value, str):
            raise TypeError(f'{path}: expected str, got {type(value).__name__}')
        return value

    origin = get_origin(inner)
    if origin is Literal:
        allowed = get_args(inner)
        if not _literal_matches(value, allowed):
            raise ValueError(f'{path}: {value!r} not in {allowed!r}')
        return value

    if origin is tuple:
        if not isinstance(value, tuple):
            raise TypeError(f'{path}: expected tuple, got {type(value).__name__}')
        targs = get_args(inner)
        if len(targs) == 2 and targs[1] is Ellipsis:
            elem_type = targs[0]
            return [_encode_value(item, elem_type, f'{path}[{i}]') for i, item in enumerate(value)]
        raise TypeError(f'{path}: unsupported tuple annotation {inner!r}')

    if origin is MappingABC or origin is dict:
        if not isinstance(value, MappingABC):
            raise TypeError(f'{path}: expected mapping, got {type(value).__name__}')
        ktype, vtype = get_args(inner) if get_args(inner) else (str, Any)
        if ktype is not str:
            raise TypeError(f'{path}: mapping keys must be str')
        if vtype is Any:
            return _clean_json(value, path)
        result: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError(f'{path}: mapping keys must be str, got {type(k).__name__}')
            result[k] = _encode_value(v, vtype, f'{path}.{k}')
        return result

    members = _union_members(inner)
    if members is not None:
        mset = set(members)
        if mset == {int, float}:
            if not _is_number(value):
                raise TypeError(f'{path}: expected int or finite float, got {type(value).__name__}')
            return value
        if mset == {str, int}:
            if not (isinstance(value, str) or _is_int(value)):
                raise TypeError(f'{path}: expected str or int, got {type(value).__name__}')
            return value
        if mset == _PART_CLASSES:
            return _encode_part(value, path)
        if mset == _PATCH_OP_CLASSES:
            return _encode_patch_op(value, path)
        raise TypeError(f'{path}: unsupported union {inner!r}')

    if isinstance(inner, type) and is_dataclass(inner):
        if not isinstance(value, inner):
            raise TypeError(f'{path}: expected {inner.__name__}, got {type(value).__name__}')
        return _encode_dataclass(value, path)

    raise TypeError(f'{path}: unsupported field annotation {inner!r}')


def _decode_value(value: Any, annotation: Any, path: str) -> Any:
    inner, nullable = _strip_none(annotation)
    if value is None:
        if nullable or inner is Any:
            return None
        raise ValueError(f'{path}: unexpected null')

    if inner is Any:
        return _clean_json(value, path)
    if inner is bytes:
        return _decode_bytes(value, path)
    if inner is bool:
        if not isinstance(value, bool):
            raise ValueError(f'{path}: expected bool, got {type(value).__name__}')
        return value
    if inner is int:
        if not _is_int(value):
            raise ValueError(f'{path}: expected int, got {type(value).__name__}')
        return value
    if inner is float:
        if not _is_number(value):
            raise ValueError(f'{path}: expected finite number, got {type(value).__name__}')
        return value
    if inner is str:
        if not isinstance(value, str):
            raise ValueError(f'{path}: expected str, got {type(value).__name__}')
        return value

    origin = get_origin(inner)
    if origin is Literal:
        allowed = get_args(inner)
        if not _literal_matches(value, allowed):
            raise ValueError(f'{path}: {value!r} not in {allowed!r}')
        return value

    if origin is tuple:
        if not isinstance(value, list):
            raise ValueError(f'{path}: expected list, got {type(value).__name__}')
        targs = get_args(inner)
        if len(targs) == 2 and targs[1] is Ellipsis:
            elem_type = targs[0]
            return tuple(_decode_value(item, elem_type, f'{path}[{i}]') for i, item in enumerate(value))
        raise ValueError(f'{path}: unsupported tuple annotation {inner!r}')

    if origin is MappingABC or origin is dict:
        if not isinstance(value, MappingABC):
            raise ValueError(f'{path}: expected object, got {type(value).__name__}')
        ktype, vtype = get_args(inner) if get_args(inner) else (str, Any)
        if ktype is not str:
            raise ValueError(f'{path}: mapping keys must be str')
        if vtype is Any:
            return _clean_json(value, path)
        result: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError(f'{path}: object keys must be str, got {type(k).__name__}')
            result[k] = _decode_value(v, vtype, f'{path}.{k}')
        return result

    members = _union_members(inner)
    if members is not None:
        mset = set(members)
        if mset == {int, float}:
            if not _is_number(value):
                raise ValueError(f'{path}: expected int or finite float, got {type(value).__name__}')
            return value
        if mset == {str, int}:
            if not (isinstance(value, str) or _is_int(value)):
                raise ValueError(f'{path}: expected str or int, got {type(value).__name__}')
            return value
        if mset == _PART_CLASSES:
            return _decode_part(value, path)
        if mset == _PATCH_OP_CLASSES:
            return _decode_patch_op(value, path)
        raise ValueError(f'{path}: unsupported union {inner!r}')

    if isinstance(inner, type) and is_dataclass(inner):
        return _decode_dataclass(value, inner, path)

    raise ValueError(f'{path}: unsupported field annotation {inner!r}')


def _encode_part(part: Any, path: str) -> dict[str, Any]:
    if type(part) not in _PART_CLASSES:
        raise TypeError(f'{path}: expected Part, got {type(part).__name__}')
    out = _encode_dataclass(part, path)
    return {'kind': part.kind, **out}


def _decode_part(data: Any, path: str) -> Part:
    if not isinstance(data, MappingABC):
        raise ValueError(f'{path}: expected Part object, got {type(data).__name__}')
    kind = data.get('kind')
    if not isinstance(kind, str) or kind not in PART_TYPES:
        raise ValueError(f'{path}.kind: unknown part kind {kind!r}')
    cls = PART_TYPES[kind]
    rest = {k: v for k, v in data.items() if k != 'kind'}
    return _decode_dataclass(rest, cls, path)


def _encode_patch_op(op: Any, path: str) -> dict[str, Any]:
    if type(op) not in _PATCH_OP_CLASSES:
        raise TypeError(f'{path}: expected PatchOperation, got {type(op).__name__}')
    out = _encode_dataclass(op, path)
    return {'op': op.op, **out}


def _decode_patch_op(data: Any, path: str) -> PatchOperation:
    if not isinstance(data, MappingABC):
        raise ValueError(f'{path}: expected PatchOperation object, got {type(data).__name__}')
    op = data.get('op')
    if not isinstance(op, str) or op not in PATCH_OP_TYPES:
        raise ValueError(f'{path}.op: unknown patch operation {op!r}')
    cls = PATCH_OP_TYPES[op]
    rest = {k: v for k, v in data.items() if k != 'op'}
    return _decode_dataclass(rest, cls, path)


def _encode_dataclass(obj: Any, path: str) -> dict[str, Any]:
    cls = type(obj)
    if cls is Entry:
        return _encode_entry(obj, path)
    if cls is ToolCall:
        return _encode_tool_call(obj, path)
    if cls is ToolResult:
        return _encode_tool_result(obj, path)
    if cls is NormalizedTranscript:
        if obj.schema_version != SCHEMA_VERSION:
            raise ValueError(f'{path}.schema_version: unsupported schema_version {obj.schema_version!r}')
        if obj.catalog_version != CATALOG_VERSION:
            raise ValueError(f'{path}.catalog_version: unsupported catalog_version {obj.catalog_version!r}')

    hints = _hints(cls)
    out: dict[str, Any] = {}
    for f in dataclass_fields(cls):
        value = getattr(obj, f.name)
        if value is None:
            if f.default is None:
                continue
            raise ValueError(f'{path}.{f.name}: None is not allowed')
        out[f.name] = _encode_value(value, hints[f.name], f'{path}.{f.name}')
    return out


def _decode_dataclass(data: Any, cls: type, path: str) -> Any:
    if cls is Entry:
        return _decode_entry(data, path)
    if cls is ToolCall:
        return _decode_tool_call(data, path)
    if cls is ToolResult:
        return _decode_tool_result(data, path)

    if not isinstance(data, MappingABC):
        raise ValueError(f'{path}: expected object for {cls.__name__}, got {type(data).__name__}')

    if cls is NormalizedTranscript:
        for required in ('schema_version', 'catalog_version'):
            if required not in data:
                raise ValueError(f'{path}.{required}: missing required field')

    hints = _hints(cls)
    known = {f.name: f for f in dataclass_fields(cls)}
    unknown = set(data) - set(known)
    if unknown:
        raise ValueError(f'{path}: unknown {cls.__name__} field(s): {sorted(unknown)}')

    kwargs: dict[str, Any] = {}
    for name, f in known.items():
        if name in data:
            kwargs[name] = _decode_value(data[name], hints[name], f'{path}.{name}')
        elif f.default is MISSING and f.default_factory is MISSING:
            raise ValueError(f'{path}.{name}: missing required field')

    obj = cls(**kwargs)
    if cls is NormalizedTranscript:
        if obj.schema_version != SCHEMA_VERSION:
            raise ValueError(f'{path}.schema_version: unsupported schema_version {obj.schema_version!r}')
        if obj.catalog_version != CATALOG_VERSION:
            raise ValueError(f'{path}.catalog_version: unsupported catalog_version {obj.catalog_version!r}')
    return obj


def _encode_entry(entry: Entry, path: str) -> dict[str, Any]:
    if type(entry.body) not in _ENTRY_BODY_CLASSES:
        raise TypeError(f'{path}.body: expected entry body, got {type(entry.body).__name__}')
    hints = _hints(Entry)
    out: dict[str, Any] = {'kind': entry.kind}
    for f in dataclass_fields(Entry):
        if f.name == 'body':
            out['body'] = _encode_dataclass(entry.body, f'{path}.body')
            continue
        value = getattr(entry, f.name)
        if value is None:
            if f.default is None:
                continue
            raise ValueError(f'{path}.{f.name}: None is not allowed')
        out[f.name] = _encode_value(value, hints[f.name], f'{path}.{f.name}')
    return out


def _decode_entry(data: Any, path: str) -> Entry:
    if not isinstance(data, MappingABC):
        raise ValueError(f'{path}: expected Entry object, got {type(data).__name__}')
    kind = data.get('kind')
    if not isinstance(kind, str) or kind not in ENTRY_BODY_TYPES:
        raise ValueError(f'{path}.kind: unknown entry kind {kind!r}')
    if 'body' not in data:
        raise ValueError(f'{path}.body: missing required field')

    hints = _hints(Entry)
    known = {f.name: f for f in dataclass_fields(Entry)}
    unknown = set(data) - set(known) - {'kind'}
    if unknown:
        raise ValueError(f'{path}: unknown Entry field(s): {sorted(unknown)}')

    body = _decode_dataclass(data['body'], ENTRY_BODY_TYPES[kind], f'{path}.body')
    kwargs: dict[str, Any] = {'body': body}
    for name, f in known.items():
        if name == 'body' or name not in data:
            continue
        kwargs[name] = _decode_value(data[name], hints[name], f'{path}.{name}')
    return Entry(**kwargs)


def _encode_tool_call(call: ToolCall, path: str) -> dict[str, Any]:
    spec = tool_spec(call.tool)
    if not isinstance(call.arguments, spec.args_type):
        raise TypeError(f'{path}.arguments: expected {spec.args_type.__name__}, got {type(call.arguments).__name__}')
    out: dict[str, Any] = {
        'call_id': _encode_value(call.call_id, str, f'{path}.call_id'),
        'tool': call.tool,
        'arguments': _encode_dataclass(call.arguments, f'{path}.arguments'),
        'unanswered': _encode_value(call.unanswered, bool, f'{path}.unanswered'),
    }
    if call.native is not None:
        out['native'] = _encode_value(call.native, OpaquePayload, f'{path}.native')
    return out


def _decode_tool_call(data: Any, path: str) -> ToolCall:
    if not isinstance(data, MappingABC):
        raise ValueError(f'{path}: expected ToolCall object, got {type(data).__name__}')
    unknown = set(data) - {'call_id', 'tool', 'arguments', 'unanswered', 'native'}
    if unknown:
        raise ValueError(f'{path}: unknown ToolCall field(s): {sorted(unknown)}')
    if 'call_id' not in data:
        raise ValueError(f'{path}.call_id: missing required field')
    if 'tool' not in data or not isinstance(data['tool'], str) or data['tool'] not in TOOL_SPECS:
        raise ValueError(f'{path}.tool: unknown normalized tool {data.get("tool")!r}')
    if 'arguments' not in data:
        raise ValueError(f'{path}.arguments: missing required field')

    spec = TOOL_SPECS[data['tool']]
    call_id = _decode_value(data['call_id'], str, f'{path}.call_id')
    arguments = _decode_dataclass(data['arguments'], spec.args_type, f'{path}.arguments')
    unanswered = _decode_value(data['unanswered'], bool, f'{path}.unanswered') if 'unanswered' in data else False
    native = _decode_value(data['native'], OpaquePayload | None, f'{path}.native') if 'native' in data else None
    return ToolCall(call_id=call_id, tool=spec.name, arguments=arguments, unanswered=unanswered, native=native)


def _encode_tool_result(result: ToolResult, path: str) -> dict[str, Any]:
    spec = tool_spec(result.tool)
    if result.detail is not None and not isinstance(result.detail, spec.detail_type):
        raise TypeError(f'{path}.detail: expected {spec.detail_type.__name__}, got {type(result.detail).__name__}')
    if result.detail is None and result.interruption is None:
        raise ValueError(f'{path}.detail: None is allowed only when interruption is set')
    out: dict[str, Any] = {
        'call_id': _encode_value(result.call_id, str, f'{path}.call_id'),
        'tool': result.tool,
        'content': [_encode_part(part, f'{path}.content[{i}]') for i, part in enumerate(result.content)],
    }
    if result.detail is not None:
        out['detail'] = _encode_dataclass(result.detail, f'{path}.detail')
    if result.interruption is not None:
        out['interruption'] = _encode_dataclass(result.interruption, f'{path}.interruption')
    if result.native is not None:
        out['native'] = _encode_value(result.native, OpaquePayload, f'{path}.native')
    return out


def _decode_tool_result(data: Any, path: str) -> ToolResult:
    if not isinstance(data, MappingABC):
        raise ValueError(f'{path}: expected ToolResult object, got {type(data).__name__}')
    unknown = set(data) - {'call_id', 'tool', 'content', 'detail', 'interruption', 'native'}
    if unknown:
        raise ValueError(f'{path}: unknown ToolResult field(s): {sorted(unknown)}')
    if 'call_id' not in data:
        raise ValueError(f'{path}.call_id: missing required field')
    if 'tool' not in data or not isinstance(data['tool'], str) or data['tool'] not in TOOL_SPECS:
        raise ValueError(f'{path}.tool: unknown normalized tool {data.get("tool")!r}')

    spec = TOOL_SPECS[data['tool']]
    call_id = _decode_value(data['call_id'], str, f'{path}.call_id')
    content_raw = data.get('content', [])
    if not isinstance(content_raw, list):
        raise ValueError(f'{path}.content: expected list, got {type(content_raw).__name__}')
    content = tuple(_decode_part(item, f'{path}.content[{i}]') for i, item in enumerate(content_raw))
    detail_raw = data.get('detail')
    detail = _decode_dataclass(detail_raw, spec.detail_type, f'{path}.detail') if detail_raw is not None else None
    interruption = (
        _decode_dataclass(data['interruption'], core.Interruption, f'{path}.interruption')
        if 'interruption' in data and data['interruption'] is not None
        else None
    )
    if detail is None and interruption is None:
        raise ValueError(f'{path}.detail: missing required field')
    native = _decode_value(data['native'], OpaquePayload | None, f'{path}.native') if 'native' in data else None
    return ToolResult(
        call_id=call_id,
        tool=spec.name,
        content=content,
        detail=detail,
        interruption=interruption,
        native=native,
    )


# ---------------------------------------------------------------------------
# Public codec API
# ---------------------------------------------------------------------------


def to_data(value: Any) -> dict[str, Any]:
    """Encode a normalized schema object into a lossless, JSON-safe plain dict."""
    if type(value) in _PART_CLASSES:
        return _encode_part(value, type(value).__name__)
    if type(value) in _PATCH_OP_CLASSES:
        return _encode_patch_op(value, type(value).__name__)
    if is_dataclass(value) and not isinstance(value, type):
        return _encode_dataclass(value, type(value).__name__)
    raise TypeError(f'to_data() requires a normalized schema dataclass instance, got {type(value).__name__}')


def from_data(data: MappingABC[str, Any], cls: type = NormalizedTranscript) -> Any:
    """Decode a plain dict into `cls` (default: NormalizedTranscript)."""
    if cls is Part:
        return _decode_part(data, 'Part')
    if cls is PatchOperation:
        return _decode_patch_op(data, 'PatchOperation')
    if cls in _PART_CLASSES:
        if isinstance(data, MappingABC) and 'kind' in data:
            decoded = _decode_part(data, cls.__name__)
            if not isinstance(decoded, cls):
                raise ValueError(f'Expected {cls.__name__}, got {type(decoded).__name__}')
            return decoded
        return _decode_dataclass(data, cls, cls.__name__)
    if cls in _PATCH_OP_CLASSES:
        if isinstance(data, MappingABC) and 'op' in data:
            decoded = _decode_patch_op(data, cls.__name__)
            if not isinstance(decoded, cls):
                raise ValueError(f'Expected {cls.__name__}, got {type(decoded).__name__}')
            return decoded
        return _decode_dataclass(data, cls, cls.__name__)
    if isinstance(cls, type) and is_dataclass(cls):
        return _decode_dataclass(data, cls, cls.__name__)
    raise TypeError(f'Unsupported target type {cls!r}')


def transcript_to_data(transcript: NormalizedTranscript) -> dict[str, Any]:
    """Encode a NormalizedTranscript into a JSON-safe dict."""
    if not isinstance(transcript, NormalizedTranscript):
        raise TypeError(f'Expected NormalizedTranscript, got {type(transcript).__name__}')
    return _encode_dataclass(transcript, 'NormalizedTranscript')


def transcript_from_data(data: MappingABC[str, Any]) -> NormalizedTranscript:
    """Decode a JSON-safe dict into a NormalizedTranscript."""
    return _decode_dataclass(data, NormalizedTranscript, 'NormalizedTranscript')


def turn_to_data(turn: Turn) -> dict[str, Any]:
    """Encode a Turn into a JSON-safe dict."""
    if not isinstance(turn, Turn):
        raise TypeError(f'Expected Turn, got {type(turn).__name__}')
    return _encode_dataclass(turn, 'Turn')


def turn_from_data(data: MappingABC[str, Any]) -> Turn:
    """Decode a JSON-safe dict into a Turn."""
    return _decode_dataclass(data, Turn, 'Turn')


def entry_to_data(entry: Entry) -> dict[str, Any]:
    """Encode an Entry into a JSON-safe dict."""
    if not isinstance(entry, Entry):
        raise TypeError(f'Expected Entry, got {type(entry).__name__}')
    return _encode_entry(entry, 'Entry')


def entry_from_data(data: MappingABC[str, Any]) -> Entry:
    """Decode a JSON-safe dict into an Entry."""
    return _decode_entry(data, 'Entry')


def part_to_data(part: Part) -> dict[str, Any]:
    """Encode a Part into a JSON-safe dict."""
    return _encode_part(part, 'Part')


def part_from_data(data: MappingABC[str, Any]) -> Part:
    """Decode a JSON-safe dict into a Part."""
    return _decode_part(data, 'Part')
