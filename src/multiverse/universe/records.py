"""Reading an agent's records so that a damaged file is reported by name and reason, never raised through its neighbours.

An agent's directory holds `properties.json` (identity and what it reported) and `runtime.json` (the current
launch). Either can be damaged: truncated by a crash, emptied, replaced by something that is not a JSON object,
unreadable, or holding a value of the wrong type. `properties` and `runtime` read one file and raise a
RecordError, which says which file and why in one line, for the caller to report instead of crashing. They check
only what a reader depends on, not a schema: a record that merely lacks a field is still readable.
"""
from pathlib import Path
from dataclasses import dataclass
import errno
import json
import os
import re

from ..store import open_replaced

MAX_BYTES = 8 * 1024 * 1024  # a record is a few kilobytes; a file this large is not one

# Fields the dashboard and listings show as text. When one is present it is a string. The first three identify
# the agent, so they are never null; the others may be, and a listing shows a null as empty text.
IDENTITY_FIELDS = ("id", "name", "harness")
TEXT_FIELDS = (*IDENTITY_FIELDS, "phase", "summary", "task")


class RecordError(ValueError):
    """An agent record that cannot be used: `.file` is its path, `.reason` one line, `.data` what was parsed (or None)."""

    def __init__(self, file, reason, data=None):
        self.file, self.reason, self.data = Path(file), reason, data
        super().__init__(f"{self.file.name}: {reason}")


def _kind(value):
    return {dict: "an object", list: "a list", str: "a string", bool: "a boolean", int: "a number",
            float: "a number", type(None): "null"}.get(type(value), type(value).__name__)


@dataclass
class ReadBudget:
    remaining: int | None  # None keeps strict decoding without a byte cap for growing files.
    files: int = 1024


def _unique(pairs):
    found = {}
    for key, value in pairs:
        if key in found:
            raise ValueError('duplicate JSON object fields')
        found[key] = value
    return found


def _object(path, *, missing_ok=False, growing=False, budget=None):
    """A JSON object, or None for exhausted ENOENT with missing_ok; other failures are RecordError."""
    path = Path(path)
    max_bytes = None if growing else MAX_BYTES
    if budget is not None:
        if budget.files <= 0 or (budget.remaining is not None and budget.remaining <= 0):
            raise RecordError(path, 'ledger read budget exhausted')
        if budget.remaining is not None:
            max_bytes = min(MAX_BYTES, budget.remaining)
        budget.files -= 1
    try:
        with open_replaced(path) as stream:
            size = os.fstat(stream.fileno()).st_size
            if max_bytes is not None and size > max_bytes:
                raise RecordError(path, f"larger than {max_bytes // (1024 * 1024)} MiB")
            raw = stream.read(size if max_bytes is None else max_bytes + 1)
            if budget is not None and budget.remaining is not None:
                budget.remaining -= len(raw)
        if max_bytes is not None and len(raw) > max_bytes:
            raise RecordError(path, f"larger than {max_bytes // (1024 * 1024)} MiB")
    except RecordError:
        raise
    except OSError as error:
        if missing_ok and error.errno == errno.ENOENT:
            return None
        raise RecordError(path, f"cannot be read: {error.strerror or type(error).__name__}") from None
    if not raw.strip():
        raise RecordError(path, "is empty")
    try:
        data = (json.loads(raw.decode("utf-8")) if budget is None else
                json.loads(raw.decode("utf-8"), object_pairs_hook=_unique))
    except UnicodeDecodeError:
        raise RecordError(path, "is not text") from None
    except RecursionError:
        raise RecordError(path, "is nested too deeply") from None
    except ValueError as error:
        raise RecordError(path, f"is not valid JSON ({error})") from None
    if not isinstance(data, dict):
        raise RecordError(path, f"must be a JSON object, not {_kind(data)}")
    return data


def ledger(path, *, budget=None):
    """An optional growing inbox ledger; size alone is not damage, unlike a launch/identity record."""
    if budget is None:
        return _object(path, missing_ok=True, growing=True) or {}
    return _object(path, missing_ok=True, growing=True, budget=budget) or {}


def properties(path, *, harness_optional=False):
    """An agent's `properties.json` as a dict; RecordError when it cannot be used.

    Own report/callback paths do not interpret the harness; harness_optional
    lets them report even when only that configuration field is damaged.
    """
    path = Path(path)
    try:
        data = _object(path)
        for key in TEXT_FIELDS:
            if harness_optional and key == 'harness':
                continue  # Agent data callbacks do not interpret the harness configuration.
            if key in data and not isinstance(data[key], str) and (data[key] is not None or key in IDENTITY_FIELDS):
                raise RecordError(path, f"{key} must be a string, not {_kind(data[key])}", data)
        return data
    except RecordError as error:
        if path.name != 'properties.json':
            raise
        try:
            path.lstat()
        except OSError:
            raise error from None  # A missing record has a separate guarded removal path.
        raise _properties_error(path, error.reason, error.data) from None


def _properties_error(path, reason, data):
    return RecordError(path, f'{reason}; {path}: repair it from a backup, or restore an intact copy', data)


def require_agent_id(path, properties):
    """Return the saved ID for a reader that needs to identify the agent."""
    identity = properties.get('id')
    if not isinstance(identity, str) or not identity.strip():
        raise _properties_error(path, 'id must be a non-empty string', properties)
    return identity


def runtime(path, *, required=False):
    """Read an optional record; launch callers must corroborate absence before treating an agent as never launched.

    Network filesystems may briefly return ENOENT while a writer replaces this file.
    Only that error is retried; damage and other I/O errors remain immediate failures.
    `required` is for callers already carrying launch authority, never optional ledgers.
    """
    path = Path(path)
    try:
        data = _object(path, missing_ok=True)
        if data is not None:
            return data
        if not required:
            return {}
        raise RecordError(path, 'is missing after retrying; current launch authority cannot be verified')
    except RecordError as error:
        if path.name != 'runtime.json':
            raise
        remedy = 'restore read access or restore' if error.reason.startswith('cannot be read:') else 'repair or restore'
        raise RecordError(path, f'{error.reason}; {remedy} {path} from a verified backup. '
            f'To close a surviving tagged terminal, use mv2 kill {path.parent.name}; only after verifying '
            'its terminal, runner and child have exited, remove this runtime.json and resume', error.data) from None


def mentions(path, value):
    """Bounded raw evidence scan; absence is useful only when the file was readable."""
    needle, tail, scanned = value.encode().lower(), b'', 0
    with open_replaced(path) as stream:
        while chunk := stream.read(65536):
            scanned += len(chunk)
            if scanned > MAX_BYTES:
                raise ValueError('file is too large to inspect safely')
            combined = tail + chunk.lower()
            # A truncated JSON string can still reserve an ASCII name/UUID
            # through Unicode escapes. Decode conservatively outside strings
            # too: a false positive refuses; it must never release a claim.
            decoded = re.sub(rb'\\u00([0-9a-f]{2})',
                             lambda match: bytes([int(match[1], 16)]), combined).lower()
            if needle in decoded:
                return True
            tail = combined[-6 * len(needle):]
    return False
