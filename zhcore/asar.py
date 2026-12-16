"""Minimal Electron ASAR reader/rebuilder with new-entry support and exe hash-slot patching."""
import json
import struct
import hashlib
from pathlib import Path

ASAR_BLOCK = 4 * 1024 * 1024


def align4(v: int) -> int:
    return v + ((4 - v % 4) % 4)


def read_header(data: bytes, path=''):
    if len(data) < 16:
        raise ValueError(f'bad asar file (too small): {path}')
    size_pickle_payload, header_size = struct.unpack_from('<II', data, 0)
    if size_pickle_payload != 4 or header_size <= 0 or len(data) < 8 + header_size:
        raise ValueError(f'bad asar header size: {path}')
    hp = data[8:8 + header_size]
    hp_size = struct.unpack_from('<I', hp, 0)[0]
    hs = struct.unpack_from('<i', hp, 4)[0]
    if hp_size != align4(4 + hs) or header_size != 4 + hp_size:
        raise ValueError(f'bad asar pickle: {path}')
    hstr = hp[8:8 + hs].decode('utf-8')
    return header_size, hstr, json.loads(hstr)


def encode_header(header) -> bytes:
    hb = json.dumps(header, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    payload = align4(4 + len(hb))
    return struct.pack('<IIII', 4, 4 + payload, payload, len(hb)) + hb + b'\0' * (payload - 4 - len(hb))


def iter_paths(header):
    def rec(prefix, node):
        files = node.get('files') if isinstance(node, dict) else None
        if not isinstance(files, dict):
            return
        for name, child in files.items():
            if not isinstance(child, dict):
                continue
            rel = f'{prefix}/{name}' if prefix else name
            if 'files' in child:
                yield from rec(rel, child)
            else:
                yield rel, child
    yield from rec('', header)


def entry_of(header, rel):
    node = header
    for part in rel.split('/'):
        node = node['files'][part]
    return node


def content_integrity(data: bytes):
    blocks = [hashlib.sha256(data[o:o + ASAR_BLOCK]).hexdigest() for o in range(0, len(data), ASAR_BLOCK)]
    if not blocks:
        blocks = [hashlib.sha256(b'').hexdigest()]
    return {'algorithm': 'SHA256', 'hash': hashlib.sha256(data).hexdigest(),
            'blockSize': ASAR_BLOCK, 'blocks': blocks}


def header_hash(hstr: str) -> str:
    return hashlib.sha256(hstr.encode('utf-8')).hexdigest()


def read_entry(data: bytes, hs: int, header, rel: str) -> bytes:
    entry = entry_of(header, rel)
    if entry.get('unpacked') or 'offset' not in entry:
        raise KeyError(f'entry not packed: {rel}')
    off, size = int(entry['offset']), int(entry['size'])
    start = 8 + hs + off
    return data[start:start + size]


def has_entry(header, rel: str) -> bool:
    try:
        entry_of(header, rel)
        return True
    except KeyError:
        return False


def rebuild(asar_path, replacements: dict, additions: dict, out_path):
    """Rewrite asar applying `replacements` (existing entries) and `additions` (new entries).

    Returns (old_hash, new_hash, new_size).
    """
    asar_path = Path(asar_path)
    data = asar_path.read_bytes()
    hs, hstr, header = read_header(data, asar_path)
    old_hash = header_hash(hstr)
    data_start = 8 + hs
    data_area = data[data_start:]

    out_chunks = []
    offset = 0
    for rel, entry in iter_paths(header):
        if entry.get('unpacked'):
            continue
        if 'link' in entry and 'size' not in entry:
            continue
        old_off, old_size = int(entry['offset']), int(entry['size'])
        payload = replacements.get(rel)
        if payload is None:
            payload = data_area[old_off:old_off + old_size]
        elif isinstance(payload, str):
            payload = payload.encode('utf-8')
        entry['size'] = len(payload)
        entry['offset'] = str(offset)
        entry['integrity'] = content_integrity(payload)
        out_chunks.append(payload)
        offset += len(payload)

    for rel, payload in additions.items():
        if not isinstance(payload, (bytes, bytearray)):
            payload = str(payload).encode('utf-8')
        node = header
        parts = rel.split('/')
        for part in parts[:-1]:
            node = node.setdefault('files', {}).setdefault(part, {'files': {}})
        node.setdefault('files', {})[parts[-1]] = {
            'size': len(payload),
            'offset': str(offset),
            'integrity': content_integrity(payload),
        }
        out_chunks.append(payload)
        offset += len(payload)

    new_hstr = json.dumps(header, separators=(',', ':'), ensure_ascii=False)
    new_header = encode_header(header)
    new_hash = header_hash(new_hstr)

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, 'wb') as f:
        f.write(new_header)
        for c in out_chunks:
            f.write(c)
    return old_hash, new_hash, len(new_header) + offset


def patch_exe_hash_bytes(exe_data: bytearray, old_hash_hex: str, new_hash_hex: str) -> int:
    old = old_hash_hex.encode('ascii')
    cnt = exe_data.count(old)
    if cnt != 1:
        raise ValueError(f'hash slot count {cnt} for {old_hash_hex[:12]} in exe')
    if old_hash_hex == new_hash_hex:
        return exe_data.find(old)
    idx = exe_data.find(old)
    exe_data[idx:idx + 64] = new_hash_hex.encode('ascii')
    return idx


def sha256_file(p) -> str:
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for b in iter(lambda: f.read(8 * 1024 * 1024), b''):
            h.update(b)
    return h.hexdigest()