"""Descriptor-anchored hash-bucket offset index (`index.dat`) for the stored normalized transcript.

Every file open, creation and atomic replacement stays strictly inside a validated directory
file descriptor (`conv_fd`) with `O_NOFOLLOW | O_NONBLOCK | S_ISREG` — never path-based opens.
`log.jsonl` and `position.json` remain the sole authoritative state; `index.dat` is a crash-safe,
rebuildable byte-offset index verified against `log_gen` (UUID) and `log_offset`.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import struct
from typing import Any

from ..store import uid
from . import transcripts

INDEX_NAME = 'index.dat'
_MAGIC = b'MV2NIDX1'
_VERSION = 9
_HEADER_FMT = '<8sI16sQQQII8x'
_HEADER_SIZE = struct.calcsize(_HEADER_FMT)  # 64 bytes
_BUCKET_FMT = '<Q'
_BUCKET_SIZE = 8
_REC_HDR_FMT = '<QII'
_REC_HDR_SIZE = struct.calcsize(_REC_HDR_FMT)  # 16 bytes
_FILE_MODE = 0o600
_BUCKET_TIERS = (256, 4096, 65536)
_GROW_LOAD = 4
_CHECK_STRIDE = 256
_LOG_CHUNK_BYTES = 65536


def open_regular_at(dir_fd: int, name: str, flags: int, mode: int = _FILE_MODE) -> int:
    """Open a regular file inside `dir_fd` without following symlinks or blocking on FIFOs."""
    try:
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode, dir_fd=dir_fd)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR, errno.EINVAL):
            raise transcripts.Unavailable('Stored normalized file is not a regular file', state='error') from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise transcripts.Unavailable('Stored normalized file is not a regular file', state='error')
        return fd
    except BaseException:
        os.close(fd)
        raise


def _uuid_bytes(text: str) -> bytes:
    cleaned = text.replace('-', '')
    if len(cleaned) != 32:
        raise transcripts.Unavailable('Stored normalized log generation is invalid', state='error')
    try:
        return bytes.fromhex(cleaned)
    except ValueError:
        raise transcripts.Unavailable('Stored normalized log generation is invalid', state='error') from None


def _hash_bucket(key_bytes: bytes, num_buckets: int) -> int:
    digest = hashlib.blake2b(key_bytes, digest_size=8).digest()
    return int.from_bytes(digest, 'little') & (num_buckets - 1)


def _pack_header(
    *,
    log_gen: bytes,
    log_offset: int,
    data_end: int,
    record_count: int,
    num_buckets: int,
    clean: int,
) -> bytes:
    return struct.pack(
        _HEADER_FMT,
        _MAGIC,
        _VERSION,
        log_gen,
        log_offset,
        data_end,
        record_count,
        num_buckets,
        clean,
    )


def _unpack_header(raw: bytes) -> dict[str, Any] | None:
    if len(raw) != _HEADER_SIZE:
        return None
    magic, version, log_gen, log_offset, data_end, record_count, num_buckets, clean = struct.unpack(_HEADER_FMT, raw)
    if (magic != _MAGIC or version != _VERSION or num_buckets not in _BUCKET_TIERS
            or data_end < _HEADER_SIZE + num_buckets * _BUCKET_SIZE):
        return None
    return {
        'log_gen': log_gen,
        'log_offset': log_offset,
        'data_end': data_end,
        'record_count': record_count,
        'num_buckets': num_buckets,
        'clean': clean,
    }


def _pread_exact(fd: int, size: int, offset: int) -> bytes:
    out = bytearray()
    pos = offset
    remaining = size
    while remaining > 0:
        chunk = os.pread(fd, remaining, pos)
        if not chunk:
            break
        out.extend(chunk)
        pos += len(chunk)
        remaining -= len(chunk)
    return bytes(out)


def _pwrite_all(fd: int, data: bytes | memoryview, offset: int) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        written += os.pwrite(fd, view[written:], offset + written)


def row_key(native_id: str, native_row: str) -> str:
    return f'r\x00{native_id}\x00{native_row}'


def ref_key(native_id: str, ref: str) -> str:
    return f'f\x00{native_id}\x00{ref}'


def seq_key(seq: int) -> str:
    return f's\x00{seq}'


def turn_meta_key(native_id: str, turn_id: str) -> str:
    return f'tm\x00{native_id}\x00{turn_id}'


def turn_rows_key(native_id: str, turn_id: str) -> str:
    return f'tr\x00{native_id}\x00{turn_id}'


def turn_ord_key(native_id: str, ordinal: int) -> str:
    return f'to\x00{native_id}\x00{ordinal}'


def written_src_key(native_id: str, src_row: str) -> str:
    return f'ws\x00{native_id}\x00{src_row}'


def alias_target_key(native_id: str, target_row: str) -> str:
    return f'at\x00{native_id}\x00{target_row}'


def native_read_key(native_id: str) -> str:
    return f'nr\x00{native_id}'


def rotate_alias_key(native_id: str) -> str:
    return f'ra\x00{native_id}'


def call_results_key(call_row: str) -> str:
    return f'cr\x00{call_row}'


def entry_updates_key(native_row: str) -> str:
    return f'eu\x00{native_row}'


def is_native_read_record(rec: dict[str, Any]) -> bool:
    """Return True when a committed log record proves this session's own native file was read."""
    op = rec.get('op')
    return op == 'row' or (op in ('alias', 'meta') and rec.get('native_read') is True)


def index_entries_for_log_record(
    rec: dict[str, Any],
    offset: int,
    length: int,
) -> list[tuple[str, dict[str, Any]]]:
    """Derive index (key, value) pairs for one committed log.jsonl record at (offset, length)."""
    op = rec.get('op')
    out: list[tuple[str, dict[str, Any]]] = []
    if op == 'row':
        nid = rec.get('native_id') or ''
        nrow = rec.get('native_row') or ''
        if nid and nrow:
            rval: dict[str, Any] = {
                'k': 'row',
                'rs': rec.get('row_seq', 0),
                't': rec.get('turn_id'),
                'bs': rec.get('boundary_seq', 0),
                'seqs': rec.get('seqs') or [],
            }
            if rec.get('session_ord') is not None:
                rval['so'] = rec['session_ord']
            if rec.get('shareable') is False:
                rval['sh'] = False
            out.append((row_key(nid, nrow), rval))
            tid = rec.get('turn_id')
            if tid:
                tr_val: dict[str, Any] = {
                    'k': 'tr',
                    'row': nrow,
                    'rs': rec.get('row_seq', 0),
                }
                if rec.get('session_ord') is not None:
                    tr_val['so'] = rec['session_ord']
                out.append((turn_rows_key(nid, tid), tr_val))
    elif op == 'entry':
        nid = rec.get('native_id') or ''
        nrow = rec.get('native_row') or ''
        seq = rec.get('seq')
        part = rec.get('part_index', 0)
        rseq = rec.get('row_seq', seq or 0)
        tid = rec.get('turn_id') or 'preamble'
        entry_data = rec.get('entry') or {}
        init_ab = bool(entry_data.get('abandoned', False))
        val: dict[str, Any] = {
            'k': 'e',
            'seq': seq,
            'p': part,
            'rs': rseq,
            't': tid,
            'o': offset,
            'l': length,
            'ab': init_ab,
        }
        if rec.get('caused_by_row') is not None:
            val['cb'] = rec['caused_by_row']
        if rec.get('caused_by_row_seq') is not None:
            val['cbrs'] = rec['caused_by_row_seq']
        rl = rec.get('result_link')
        if isinstance(rl, dict) and isinstance(rl.get('call_row'), str) and rl['call_row']:
            val['rl'] = {
                'cr': rl['call_row'],
                'ans': bool(rl.get('answers')),
                'ict': bool(rl.get('in_call_turn')),
            }
            if nrow:
                ebody = entry_data.get('body') if isinstance(entry_data.get('body'), dict) else {}
                out.append((call_results_key(rl['call_row']), {
                    'k': 'cr',
                    'row': nrow,
                    'p': part,
                    'ans': bool(rl.get('answers')),
                    'ict': bool(rl.get('in_call_turn')),
                    'cid': ebody.get('call_id'),
                }))
        if rec.get('caused_by_row') and nrow:
            eu_e: dict[str, Any] = {
                'k': 'eu',
                'is_entry': True,
                'nid': nid,
                'tnid': rec.get('target_nid') or nid,
                'by': rec.get('by_nid') or nid,
                'seq': seq,
                'p': part,
                'rs': rseq,
                't': tid,
                'o': offset,
                'l': length,
                'cb': rec['caused_by_row'],
                'same': bool(rec.get('caused_by_row') == nrow),
            }
            if rec.get('caused_by_row_seq') is not None:
                eu_e['cbrs'] = rec['caused_by_row_seq']
            if 'rl' in val:
                eu_e['rl'] = val['rl']
            out.append((entry_updates_key(nrow), eu_e))
        if nid and nrow:
            out.append((row_key(nid, nrow), val))
            out.append((turn_rows_key(nid, tid), {'k': 'tr', 'row': nrow, 'rs': rseq}))
            ref = entry_data.get('ref')
            if isinstance(ref, str) and ref and ref != nrow:
                out.append((ref_key(nid, ref), {'k': 'ref', 'row': nrow, 'rs': rseq}))
        if seq is not None:
            sval: dict[str, Any] = {
                'k': 's',
                'nid': nid,
                'row': nrow,
                'p': part,
                'rs': rseq,
                't': tid,
                'o': offset,
                'l': length,
            }
            if 'rl' in val:
                sval['rl'] = val['rl']
            out.append((seq_key(seq), sval))
    elif op in ('update', 'patch_unanswered'):
        nid = rec.get('native_id') or ''
        nrow = rec.get('native_row') or ''
        seq = rec.get('seq')
        part = rec.get('part_index', 0)
        uval: dict[str, Any] = {
            'k': 'u' if op == 'update' else 'pu',
            'seq': seq,
            'p': part,
            'o': offset,
            'l': length,
        }
        tnid = rec.get('target_nid') or nid
        if tnid:
            uval['tnid'] = tnid
        if rec.get('caused_by_row') is not None:
            uval['cb'] = rec['caused_by_row']
        if rec.get('caused_by_row_seq') is not None:
            uval['cbrs'] = rec['caused_by_row_seq']
        if rec.get('by_nid') is not None:
            uval['by'] = rec['by_nid']
        rl = rec.get('result_link')
        if isinstance(rl, dict) and isinstance(rl.get('call_row'), str) and rl['call_row']:
            uval['rl'] = {
                'cr': rl['call_row'],
                'ans': bool(rl.get('answers')),
                'ict': bool(rl.get('in_call_turn')),
            }
        if nid and nrow:
            out.append((row_key(nid, nrow), uval))
        if seq is not None:
            out.append((seq_key(seq), uval))
        if op == 'update' and nrow:
            eu_val = {
                **uval,
                'k': 'eu',
                'nid': nid,
                'tnid': rec.get('target_nid') or nid,
                'same': bool(rec.get('caused_by_row') == nrow),
            }
            out.append((entry_updates_key(nrow), eu_val))
            if 'rl' in uval:
                entry_data = rec.get('entry') if isinstance(rec.get('entry'), dict) else {}
                ebody = entry_data.get('body') if isinstance(entry_data.get('body'), dict) else {}
                out.append((call_results_key(rl['call_row']), {
                    'k': 'cr',
                    'row': nrow,
                    'p': part,
                    'ans': bool(rl.get('answers')),
                    'ict': bool(rl.get('in_call_turn')),
                    'cid': ebody.get('call_id'),
                }))
    elif op == 'turn':
        nid = rec.get('native_id') or ''
        tid = rec.get('turn_id') or ''
        if nid and tid:
            tval: dict[str, Any] = {'k': 'tm', 'o': offset, 'l': length}
            if rec.get('row_seq') is not None:
                tval['rs'] = rec['row_seq']
            if rec.get('caused_by_row') is not None:
                tval['cb'] = rec['caused_by_row']
            if rec.get('caused_by_row_seq') is not None:
                tval['cbrs'] = rec['caused_by_row_seq']
            out.append((turn_meta_key(nid, tid), tval))
    elif op == 'turn_ord':
        nid = rec.get('native_id') or ''
        ord_idx = rec.get('ord')
        tid = rec.get('turn_id') or ''
        if nid and type(ord_idx) is int and tid:
            val: dict[str, Any] = {'k': 'to', 't': tid}
            if rec.get('rs') is not None:
                val['rs'] = rec['rs']
            out.append((turn_ord_key(nid, ord_idx), val))
    elif op == 'alias':
        nid = rec.get('native_id') or ''
        alias_row = rec.get('alias_row') or ''
        target_nid = rec.get('target_native_id') or ''
        target_row = rec.get('target_row') or ''
        if nid and alias_row and target_nid and target_row:
            aval: dict[str, Any] = {
                'k': 'a',
                'to_nid': target_nid,
                'to_row': target_row,
                'kind': rec.get('kind', 'match'),
                'rs': rec.get('row_seq', 0),
                't': rec.get('turn_id'),
                'o': offset,
            }
            if rec.get('from_nid') is not None:
                aval['from_nid'] = rec['from_nid']
            if rec.get('session_ord') is not None:
                aval['so'] = rec['session_ord']
            if rec.get('native_read') is True:
                aval['nr'] = True
            if rec.get('kind') == 'retained':
                if rec.get('src_o') is not None and rec.get('src_l') is not None:
                    aval['so_o'] = rec['src_o']
                    aval['so_l'] = rec['src_l']
                if rec.get('src_seq') is not None:
                    aval['src_seq'] = rec['src_seq']
                if rec.get('src_p') is not None:
                    aval['src_p'] = rec['src_p']
                aval['pu_cut'] = rec['pu_cut'] if rec.get('pu_cut') is not None else offset
                rl = rec.get('result_link')
                if isinstance(rl, dict) and isinstance(rl.get('call_row'), str) and rl['call_row']:
                    aval['rl'] = {
                        'cr': rl['call_row'],
                        'ans': bool(rl.get('answers')),
                        'ict': bool(rl.get('in_call_turn')),
                    }
            out.append((row_key(nid, alias_row), aval))
            if rec.get('kind') == 'rotate' and alias_row != target_row:
                out.append((alias_target_key(nid, target_row), {'k': 'at', 'row': alias_row}))
            tid = rec.get('turn_id')
            if tid:
                tr_val = {
                    'k': 'tr',
                    'row': alias_row,
                    'rs': rec.get('row_seq', 0),
                    'to_nid': target_nid,
                    'o': offset,
                    **({'wo': rec['written_ord']} if rec.get('written_ord') is not None else {}),
                    **({'so': rec['session_ord']} if rec.get('session_ord') is not None else {}),
                }
                out.append((turn_rows_key(nid, tid), tr_val))
    elif op == 'written_link':
        nid = rec.get('native_id') or ''
        nrow = rec.get('native_row') or ''
        if nid and nrow:
            wval: dict[str, Any] = {
                'k': 'w',
                'src_nid': rec.get('src_native_id'),
                'src_row': rec.get('src_row'),
                'src_p': rec.get('src_part'),
                'src_seq': rec.get('src_seq'),
                'src_rs': rec.get('src_row_seq'),
                't': rec.get('turn_id'),
                'ki': rec.get('kept_index'),
                'lo': rec.get('link_order', 0),
                'pu_cut': rec['pu_cut'] if rec.get('pu_cut') is not None else offset,
            }
            if rec.get('written_ord') is not None:
                wval['wo'] = rec['written_ord']
            if rec.get('cum_row_seq') is not None:
                wval['crs'] = rec['cum_row_seq']
            if rec.get('src_o') is not None and rec.get('src_l') is not None:
                wval['so_o'] = rec['src_o']
                wval['so_l'] = rec['src_l']
            alt_src_rows = [r for r in (rec.get('alt_src_rows') or ()) if isinstance(r, str) and r]
            if alt_src_rows:
                wval['alt_src_rows'] = alt_src_rows
            rl = rec.get('result_link')
            if isinstance(rl, dict) and isinstance(rl.get('call_row'), str) and rl['call_row']:
                wval['rl'] = {
                    'cr': rl['call_row'],
                    'ans': bool(rl.get('answers')),
                    'ict': bool(rl.get('in_call_turn')),
                }
                if rec.get('kept_index') is None:
                    out.append((call_results_key(rl['call_row']), {
                        'k': 'cr',
                        'row': nrow,
                        'p': rec.get('link_order', 0),
                        'w_nid': nid,
                        'ans': bool(rl.get('answers')),
                        'ict': bool(rl.get('in_call_turn')),
                        'cid': rl.get('call_id'),
                        'wo': rec.get('written_ord'),
                    }))
            out.append((row_key(nid, nrow), wval))
            tid = rec.get('turn_id')
            if tid:
                trval: dict[str, Any] = {
                    'k': 'tr',
                    'row': nrow,
                    'rs': rec.get('src_row_seq') or 0,
                }
                if rec.get('written_ord') is not None:
                    trval['wo'] = rec['written_ord']
                out.append((turn_rows_key(nid, tid), trval))
            src_row = rec.get('src_row')
            if (rec.get('written_ord') is not None
                    and rec.get('kept_index') is None and rec.get('src_seq') is not None):
                seen_src_names: set[str] = set()
                for sname in (src_row, *alt_src_rows):
                    if isinstance(sname, str) and sname and sname not in seen_src_names:
                        seen_src_names.add(sname)
                        out.append((written_src_key(nid, sname), {
                            'k': 'ws', 'wo': rec['written_ord'], 'rs': rec.get('src_row_seq'), 'row': nrow,
                        }))
    return out


class HashIndex:
    """Descriptor-bound hash-bucket index handle (`conv_fd/index.dat`)."""

    def __init__(self, fd: int, header: dict[str, Any], *, reader=None):
        self.fd = fd
        self.reader = reader
        self._ops = 0
        self.log_gen: bytes = header['log_gen']
        self.log_offset: int = header['log_offset']
        self.data_end: int = header['data_end']
        self.record_count: int = header['record_count']
        self.num_buckets: int = header['num_buckets']
        self.clean: int = header['clean']

    def tick(self) -> None:
        """Check the read deadline on the first op and every _CHECK_STRIDE ops thereafter."""
        if self.reader is None:
            return
        if self._ops == 0 or self._ops % _CHECK_STRIDE == 0:
            self.reader.check()
        self._ops += 1

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self) -> 'HashIndex':
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def get_all(self, key: str) -> list[dict[str, Any]]:
        """Return all indexed values for `key` in chronological (append) order."""
        self.tick()
        key_bytes = key.encode('utf-8')
        bucket = _hash_bucket(key_bytes, self.num_buckets)
        head_raw = _pread_exact(self.fd, _BUCKET_SIZE, _HEADER_SIZE + bucket * _BUCKET_SIZE)
        if len(head_raw) != _BUCKET_SIZE:
            return []
        offset = struct.unpack(_BUCKET_FMT, head_raw)[0]
        found: list[dict[str, Any]] = []
        visited = 0
        while offset != 0:
            if visited > 0:
                self.tick()
            if offset < _HEADER_SIZE + self.num_buckets * _BUCKET_SIZE or offset >= self.data_end:
                raise transcripts.Unavailable('Stored normalized index is damaged', state='error')
            hdr_raw = _pread_exact(self.fd, _REC_HDR_SIZE, offset)
            if len(hdr_raw) != _REC_HDR_SIZE:
                raise transcripts.Unavailable('Stored normalized index is truncated', state='error')
            prev_off, key_len, val_len = struct.unpack(_REC_HDR_FMT, hdr_raw)
            if offset + _REC_HDR_SIZE + key_len + val_len > self.data_end:
                raise transcripts.Unavailable('Stored normalized index record exceeds index bounds', state='error')
            body = _pread_exact(self.fd, key_len + val_len, offset + _REC_HDR_SIZE)
            if len(body) != key_len + val_len:
                raise transcripts.Unavailable('Stored normalized index record is truncated', state='error')
            if key_len == len(key_bytes) and body[:key_len] == key_bytes:
                found.append(json.loads(body[key_len:].decode('utf-8')))
            offset = prev_off
            visited += 1
            if visited > self.record_count + 1:
                raise transcripts.Unavailable('Stored normalized index contains a cycle', state='error')
        found.reverse()
        return found

    def needs_grow(self, adding: int = 0) -> bool:
        return (self.num_buckets < _BUCKET_TIERS[-1]
                and (self.record_count + adding) > self.num_buckets * _GROW_LOAD)

    def append_batch(self, pairs: list[tuple[str, dict[str, Any]]], new_log_offset: int) -> None:
        """Append (key, value) pairs in place with explicit dirty -> data/buckets -> clean fsync barriers."""
        if not pairs and new_log_offset == self.log_offset and self.clean == 1:
            return
        # Barrier 1: persist dirty header (clean=0) BEFORE mutating data or bucket heads.
        _pwrite_all(self.fd, _pack_header(
            log_gen=self.log_gen,
            log_offset=self.log_offset,
            data_end=self.data_end,
            record_count=self.record_count,
            num_buckets=self.num_buckets,
            clean=0,
        ), 0)
        os.fsync(self.fd)
        bucket_heads: dict[int, int] = {}
        buf = bytearray()
        cur_end = self.data_end
        for key, value in pairs:
            key_bytes = key.encode('utf-8')
            val_bytes = json.dumps(value, ensure_ascii=True, separators=(',', ':')).encode('utf-8')
            bucket = _hash_bucket(key_bytes, self.num_buckets)
            if bucket not in bucket_heads:
                raw = _pread_exact(self.fd, _BUCKET_SIZE, _HEADER_SIZE + bucket * _BUCKET_SIZE)
                bucket_heads[bucket] = struct.unpack(_BUCKET_FMT, raw)[0] if len(raw) == _BUCKET_SIZE else 0
            prev = bucket_heads[bucket]
            rec_off = cur_end
            buf.extend(struct.pack(_REC_HDR_FMT, prev, len(key_bytes), len(val_bytes)))
            buf.extend(key_bytes)
            buf.extend(val_bytes)
            bucket_heads[bucket] = rec_off
            cur_end += _REC_HDR_SIZE + len(key_bytes) + len(val_bytes)
            self.record_count += 1
        if buf:
            _pwrite_all(self.fd, buf, self.data_end)
        for bucket, head in bucket_heads.items():
            _pwrite_all(self.fd, struct.pack(_BUCKET_FMT, head), _HEADER_SIZE + bucket * _BUCKET_SIZE)
        # Barrier 2: persist all new data and bucket pointers BEFORE marking clean=1.
        os.fsync(self.fd)
        self.data_end = cur_end
        self.log_offset = new_log_offset
        self.clean = 1
        _pwrite_all(self.fd, _pack_header(
            log_gen=self.log_gen,
            log_offset=self.log_offset,
            data_end=self.data_end,
            record_count=self.record_count,
            num_buckets=self.num_buckets,
            clean=1,
        ), 0)
        os.fsync(self.fd)


def _stream_log_slice(
    conv_fd: int,
    start_offset: int,
    end_offset: int,
    *,
    reader=None,
):
    """Yield (record_dict, byte_offset, byte_length) from log.jsonl in [start_offset, end_offset)."""
    if end_offset <= start_offset:
        return
    if reader is not None:
        reader.check()
    try:
        fd = open_regular_at(conv_fd, 'log.jsonl', os.O_RDONLY)
    except FileNotFoundError:
        raise transcripts.Unavailable('Stored normalized log is missing', state='error') from None
    try:
        size = os.fstat(fd).st_size
        if size < end_offset:
            raise transcripts.Unavailable('Stored normalized log is truncated', state='error')
        os.lseek(fd, start_offset, os.SEEK_SET)
        remaining = end_offset - start_offset
        buf = b''
        line_offset = start_offset
        parsed = 0
        while remaining > 0:
            if reader is not None:
                reader.check()
            chunk = os.read(fd, min(_LOG_CHUNK_BYTES, remaining))
            if not chunk:
                raise transcripts.Unavailable('Stored normalized log is truncated', state='error')
            remaining -= len(chunk)
            buf += chunk
            while True:
                nl = buf.find(b'\n')
                if nl < 0:
                    break
                raw_line = buf[:nl]
                line_len = nl + 1
                buf = buf[line_len:]
                if reader is not None and parsed % _CHECK_STRIDE == 0:
                    reader.check()
                parsed += 1
                if raw_line:
                    rec = json.loads(raw_line.decode('utf-8'))
                    if not isinstance(rec, dict) or not isinstance(rec.get('op'), str):
                        raise transcripts.Unavailable('Stored normalized log contains a damaged record', state='error')
                    yield rec, line_offset, len(raw_line)
                line_offset += line_len
        if buf:
            if reader is not None:
                reader.check()
            rec = json.loads(buf.decode('utf-8'))
            if not isinstance(rec, dict) or not isinstance(rec.get('op'), str):
                raise transcripts.Unavailable('Stored normalized log contains a damaged record', state='error')
            yield rec, line_offset, len(buf)
    finally:
        os.close(fd)


def _choose_buckets(estimated_records: int, min_buckets: int = _BUCKET_TIERS[0]) -> int:
    for tier in _BUCKET_TIERS:
        if tier >= min_buckets and estimated_records <= tier * _GROW_LOAD:
            return tier
    return _BUCKET_TIERS[-1]


def rebuild_index(
    conv_fd: int,
    log_gen_str: str,
    committed_offset: int,
    *,
    min_buckets: int = _BUCKET_TIERS[0],
    reader=None,
) -> HashIndex:
    """Build a fresh index.dat from log.jsonl[0:committed_offset] via temp + atomic dir_fd replace."""
    if reader is not None:
        reader.check()
    log_gen = _uuid_bytes(log_gen_str)
    # Collect pairs streaming from log.jsonl; choose bucket tier from actual record count.
    pairs: list[tuple[str, dict[str, Any]]] = []
    seen_native_read: set[str] = set()
    seen_rotate_alias: set[str] = set()
    for rec, off, length in _stream_log_slice(conv_fd, 0, committed_offset, reader=reader):
        pairs.extend(index_entries_for_log_record(rec, off, length))
        op = rec.get('op')
        if is_native_read_record(rec):
            nid = rec.get('native_id')
            if isinstance(nid, str) and nid and nid not in seen_native_read:
                seen_native_read.add(nid)
                pairs.append((native_read_key(nid), {'k': 'nr'}))
        if op == 'alias' and rec.get('kind') == 'rotate':
            nid = rec.get('native_id')
            if isinstance(nid, str) and nid and nid not in seen_rotate_alias:
                seen_rotate_alias.add(nid)
                pairs.append((rotate_alias_key(nid), {'k': 'ra'}))
    if reader is not None:
        reader.check()
    num_buckets = _choose_buckets(len(pairs), min_buckets=min_buckets)
    buckets = [0] * num_buckets
    data_start = _HEADER_SIZE + num_buckets * _BUCKET_SIZE
    cur_end = data_start
    data_buf = bytearray()
    for idx, (key, value) in enumerate(pairs):
        if reader is not None and idx % _CHECK_STRIDE == 0:
            reader.check()
        key_bytes = key.encode('utf-8')
        val_bytes = json.dumps(value, ensure_ascii=True, separators=(',', ':')).encode('utf-8')
        b = _hash_bucket(key_bytes, num_buckets)
        prev = buckets[b]
        rec_off = cur_end
        data_buf.extend(struct.pack(_REC_HDR_FMT, prev, len(key_bytes), len(val_bytes)))
        data_buf.extend(key_bytes)
        data_buf.extend(val_bytes)
        buckets[b] = rec_off
        cur_end += _REC_HDR_SIZE + len(key_bytes) + len(val_bytes)

    header_bytes = _pack_header(
        log_gen=log_gen,
        log_offset=committed_offset,
        data_end=cur_end,
        record_count=len(pairs),
        num_buckets=num_buckets,
        clean=1,
    )
    bucket_bytes = struct.pack(f'<{num_buckets}Q', *buckets)

    temp_name = f'.index-{uid()}'
    fd = os.open(temp_name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, _FILE_MODE, dir_fd=conv_fd)
    replaced = False
    try:
        os.fchmod(fd, _FILE_MODE)
        _pwrite_all(fd, header_bytes, 0)
        _pwrite_all(fd, bucket_bytes, _HEADER_SIZE)
        if data_buf:
            _pwrite_all(fd, data_buf, data_start)
        os.fsync(fd)
        # Validate any existing target is not a symlink/special file before replacing.
        try:
            existing_fd = open_regular_at(conv_fd, INDEX_NAME, os.O_RDONLY)
            os.close(existing_fd)
        except FileNotFoundError:
            pass
        os.replace(temp_name, INDEX_NAME, src_dir_fd=conv_fd, dst_dir_fd=conv_fd)
        replaced = True
        header = {
            'log_gen': log_gen,
            'log_offset': committed_offset,
            'data_end': cur_end,
            'record_count': len(pairs),
            'num_buckets': num_buckets,
            'clean': 1,
        }
        return HashIndex(fd, header, reader=reader)
    except BaseException:
        os.close(fd)
        if not replaced:
            try:
                os.unlink(temp_name, dir_fd=conv_fd)
            except OSError:
                pass
        raise


def open_index(
    conv_fd: int,
    log_gen_str: str,
    committed_offset: int,
    *,
    writable: bool = False,
    reader=None,
) -> HashIndex:
    """Open index.dat anchored in conv_fd, catching up or rebuilding safely if stale/unclean/missing."""
    if reader is not None:
        reader.check()
    log_gen = _uuid_bytes(log_gen_str)
    flags = os.O_RDWR if writable else os.O_RDONLY
    try:
        fd = open_regular_at(conv_fd, INDEX_NAME, flags)
    except FileNotFoundError:
        return rebuild_index(conv_fd, log_gen_str, committed_offset, reader=reader)

    idx: HashIndex | None = None
    try:
        info = os.fstat(fd)
        header = _unpack_header(_pread_exact(fd, _HEADER_SIZE, 0))
        if (header is not None
                and header['clean'] == 1
                and header['log_gen'] == log_gen
                and header['data_end'] <= info.st_size):
            if header['log_offset'] == committed_offset:
                owned_fd, fd = fd, -1
                return HashIndex(owned_fd, header, reader=reader)
            if header['log_offset'] < committed_offset:
                # Tail catch-up from clean prior offset (e.g. crash right between position commit and index update).
                if not writable:
                    os.close(fd)
                    fd = -1
                    fd = open_regular_at(conv_fd, INDEX_NAME, os.O_RDWR)
                owned_fd, fd = fd, -1
                idx = HashIndex(owned_fd, header, reader=reader)
                tail_pairs: list[tuple[str, dict[str, Any]]] = []
                seen_native_read: set[str] = set()
                seen_rotate_alias: set[str] = set()
                for rec, off, length in _stream_log_slice(conv_fd, header['log_offset'], committed_offset, reader=reader):
                    tail_pairs.extend(index_entries_for_log_record(rec, off, length))
                    op = rec.get('op')
                    if is_native_read_record(rec):
                        nid = rec.get('native_id')
                        if isinstance(nid, str) and nid and nid not in seen_native_read:
                            seen_native_read.add(nid)
                            if not idx.get_all(native_read_key(nid)):
                                tail_pairs.append((native_read_key(nid), {'k': 'nr'}))
                    if op == 'alias' and rec.get('kind') == 'rotate':
                        nid = rec.get('native_id')
                        if isinstance(nid, str) and nid and nid not in seen_rotate_alias:
                            seen_rotate_alias.add(nid)
                            if not idx.get_all(rotate_alias_key(nid)):
                                tail_pairs.append((rotate_alias_key(nid), {'k': 'ra'}))
                if idx.needs_grow(len(tail_pairs)):
                    next_tier = next((t for t in _BUCKET_TIERS if t > idx.num_buckets), _BUCKET_TIERS[-1])
                    idx.close()
                    idx = None
                    return rebuild_index(conv_fd, log_gen_str, committed_offset, min_buckets=next_tier, reader=reader)
                idx.append_batch(tail_pairs, committed_offset)
                result, idx = idx, None
                return result
    except BaseException:
        if idx is not None:
            idx.close()
        if fd >= 0:
            os.close(fd)
        raise

    if fd >= 0:
        os.close(fd)
    return rebuild_index(conv_fd, log_gen_str, committed_offset, reader=reader)


def read_log_record_at(
    log_fd: int,
    offset: int,
    length: int,
    *,
    committed_offset: int | None = None,
    reader=None,
    index: HashIndex | None = None,
) -> dict[str, Any]:
    """Read and parse one JSONL record at exact (offset, length) using os.pread within committed_offset."""
    if index is not None:
        index.tick()
    elif reader is not None:
        reader.check()
    if offset < 0 or length <= 0 or (committed_offset is not None and offset + length > committed_offset):
        raise transcripts.Unavailable('Stored normalized index offset exceeds committed log boundary', state='error')
    raw = _pread_exact(log_fd, length, offset)
    if len(raw) != length:
        raise transcripts.Unavailable('Stored normalized log record is truncated', state='error')
    rec = json.loads(raw.decode('utf-8'))
    if not isinstance(rec, dict) or not isinstance(rec.get('op'), str):
        raise transcripts.Unavailable('Stored normalized log contains a damaged record', state='error')
    return rec


def list_all_native_row_targets(
    conv_fd: int,
    committed_offset: int,
    *,
    reader=None,
) -> dict[str, dict[str, str]]:
    """Stream log.jsonl once to return `{row_id: {session_nid: concrete_owner_nid}}` for fork copy matching.

    Concrete records (`row`, `entry`, `written_link`) map `nid -> nid`; committed native-read aliases
    (`op='alias'` with `native_read=True`) map `nid -> concrete_owner_nid` of their target.
    Rows marked `shareable=False` (and any aliases targeting them) are excluded.
    """
    targets: dict[str, dict[str, tuple[str, str]]] = {}
    unshareable: set[tuple[str, str]] = set()
    for rec, _, _ in _stream_log_slice(conv_fd, 0, committed_offset, reader=reader):
        op = rec.get('op')
        if op in ('row', 'entry', 'written_link'):
            nid = rec.get('native_id')
            nrow = rec.get('native_row')
            if isinstance(nid, str) and nid and isinstance(nrow, str) and nrow:
                if op == 'row' and rec.get('shareable') is False:
                    unshareable.add((nid, nrow))
                targets.setdefault(nrow, {})[nid] = (nid, nrow)
        elif op == 'alias' and rec.get('native_read') is True:
            nid = rec.get('native_id')
            nrow = rec.get('alias_row')
            to_nid = rec.get('target_native_id')
            to_row = rec.get('target_row') or nrow
            if (isinstance(nid, str) and nid and isinstance(nrow, str) and nrow
                    and isinstance(to_nid, str) and to_nid and isinstance(to_row, str) and to_row):
                concrete = targets.get(to_row, {}).get(to_nid, (to_nid, to_row))
                targets.setdefault(nrow, {}).setdefault(nid, concrete)
    out: dict[str, dict[str, str]] = {}
    for nrow, sess_map in targets.items():
        filtered = {
            owner_nid: c_nid
            for owner_nid, (c_nid, c_row) in sess_map.items()
            if (c_nid, c_row) not in unshareable
        }
        if filtered:
            out[nrow] = filtered
    return out


def list_all_native_rows(conv_fd: int, committed_offset: int, *, reader=None) -> dict[str, list[str]]:
    """Stream log.jsonl once to return {native_row: [owner_native_id, ...]} for brand-new session fork matching."""
    targets = list_all_native_row_targets(conv_fd, committed_offset, reader=reader)
    return {row: list(sess_map) for row, sess_map in targets.items()}
