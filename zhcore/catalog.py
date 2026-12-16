"""Translation memory: installer message-id packs + our text-keyed cache + JS hardcoded pairs."""
import json
import re
from pathlib import Path

from . import jsscan
from .winutil import TM_DIR, data_dir

_PACKS = None
_CACHE = None


def _load_json(p: Path):
    return json.loads(p.read_text(encoding='utf-8'))


def user_cache_path() -> Path:
    return data_dir() / 'text_cache_user.json'


def load_packs():
    global _PACKS
    if _PACKS is None:
        fe = _load_json(TM_DIR / 'frontend-zh-CN.json')
        dz = _load_json(TM_DIR / 'desktop-zh-CN.json')
        de = _load_json(TM_DIR / 'desktop-extra-zh-CN.json')
        desktop = dict(dz)
        desktop.update(de)
        dyn = _load_json(TM_DIR / 'dynamic-zh-CN.json')
        sta = _load_json(TM_DIR / 'statsig-zh-CN.json')
        hard = _load_json(TM_DIR / 'frontend-hardcoded-zh-CN.json')
        hard_map = {a: b for a, b in hard if isinstance(a, str) and isinstance(b, str) and a and b}
        _PACKS = {'frontend': fe, 'desktop': desktop, 'dynamic': dyn, 'statsig': sta,
                  'hardcoded': hard_map, 'dynamic_zh': dyn, 'statsig_zh': sta}
    return _PACKS


def load_cache():
    """text -> zh cache merged: built-in (14939) + user learned translations."""
    global _CACHE
    if _CACHE is None:
        base = _load_json(TM_DIR / 'text_cache.json')
        merged = {k: v for k, v in base.items() if isinstance(v, str) and v.strip()}
        up = user_cache_path()
        if up.is_file():
            try:
                for k, v in _load_json(up).items():
                    if isinstance(v, str) and v.strip():
                        merged[k] = v
            except Exception:
                pass
        _CACHE = merged
    return _CACHE


def save_user_cache(new_items: dict):
    if not new_items:
        return
    up = user_cache_path()
    cur = {}
    if up.is_file():
        try:
            cur = _load_json(up)
        except Exception:
            cur = {}
    cur.update(new_items)
    up.parent.mkdir(parents=True, exist_ok=True)
    up.write_text(json.dumps(cur, ensure_ascii=False, indent=0), encoding='utf-8')
    global _CACHE
    _CACHE = None


def compact_json(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def translate_catalog(en: dict, kind: str, zhh: dict = None) -> tuple:
    """Merge message-id pack + (app only) built-in zh-Hans catalog + text cache into en-US catalog."""
    packs = load_packs()
    cache = load_cache()
    pack = packs['frontend'] if kind == 'frontend' else packs['desktop']
    out = dict(en)
    added = 0
    for k, v in pack.items():
        if not isinstance(v, str) or not v.strip():
            continue
        if k in out:
            if out[k] != v:
                out[k] = v
        else:
            out[k] = v
            added += 1
    pack_applied = 0
    cache_applied = 0
    remaining = []
    zhh_applied = 0
    for k, v in out.items():
        if jsscan.is_eng(v):
            if kind == 'app' and zhh:
                z = zhh.get(k)
                if isinstance(z, str) and jsscan.CJK_RE.search(z):
                    out[k] = z
                    zhh_applied += 1
                    continue
            t = cache.get(v)
            if isinstance(t, str) and t.strip():
                out[k] = t
                cache_applied += 1
            else:
                remaining.append((k, v))
    stats = {'entries': len(out), 'pack_added': added, 'cache_applied': cache_applied,
             'zhh_applied': zhh_applied, 'remaining': remaining}
    return out, stats


def apply_extra_translations(catalog: dict, remaining: list, translations: dict) -> int:
    applied = 0
    for k, src in remaining:
        t = translations.get(src)
        if isinstance(t, str) and t.strip():
            catalog[k] = t
            applied += 1
    return applied


def patch_js_entries(ion_raw: bytes, hs: int, header, progress=None):
    """Patch language whitelist + DisplayNames + hardcoded UI literals inside ion-dist.asar.

    Returns (modified: {rel: bytes}, stats: dict).
    """
    packs = load_packs()
    hard = packs['hardcoded']
    cache = load_cache()
    ds = 8 + hs
    modified = {}
    stats = {'js_files': 0, 'whitelist': 0, 'hardcoded': 0, 'jsx': 0, 'attr': 0, 'display_patch': 0}
    display_target = None

    for rel, entry in _iter_js(header):
        off, size = int(entry['offset']), int(entry['size'])
        try:
            src = ion_raw[ds + off: ds + off + size].decode('utf-8')
        except UnicodeDecodeError:
            continue
        if jsscan.WHITELIST_RE.search(src):
            pass
        changed = False

        # 1) language whitelist -> add zh-CN
        def _wl(m):
            nonlocal changed, display_target
            if '"zh-CN"' in m.group(2):
                return m.group(0)
            stats['whitelist'] += 1
            changed = True
            if display_target is None:
                display_target = rel
            return m.group(1) + ',"zh-CN"]'
        new_src = jsscan.WHITELIST_RE.sub(_wl, src)
        if new_src != src:
            src = new_src

        # 2) string literal replacements
        spans = []
        seen = set()
        for start, end, raw, q in jsscan.extract_strings(src):
            if q == '`':
                continue
            lookup = raw if raw in hard else jsscan._unescape(raw)
            tr = hard.get(lookup)
            if tr and jsscan.safe_literal_for_replace(raw):
                spans.append((start, end, jsscan.escape_for_quote(tr, q)))
                seen.add((start, end))
                stats['hardcoded'] += 1
                changed = True
                continue
            # attribute-context text-cache fallback (extra strings beyond installer list)
            if raw in cache:
                before = src[max(0, start - 90):start - 1]
                if jsscan.ATTR_RE_BEFORE.search(before):
                    spans.append((start, end, jsscan.escape_for_quote(cache[raw], q)))
                    seen.add((start, end))
                    stats['attr'] += 1
                    changed = True

        # 3) JSX text fallback (text cache)
        for m in jsscan.JSX_TEXT_RE.finditer(src):
            t = m.group(1)
            key = t.strip()
            if key not in cache or (m.start(1), m.end(1)) in seen:
                continue
            tr = cache[key]
            if re.search(r'[{}<>`]', tr):
                continue
            lead = t[:len(t) - len(t.lstrip())]
            trail = t[len(t.rstrip()):]
            spans.append((m.start(1), m.end(1), lead + tr + trail))
            seen.add((m.start(1), m.end(1)))
            stats['jsx'] += 1
            changed = True

        if spans:
            spans.sort(key=lambda x: x[0], reverse=True)
            last = None
            for sp in spans:
                if last is not None and sp[1] > last:
                    continue
                src = src[:sp[0]] + sp[2] + src[sp[1]:]
                last = sp[0]
        if changed:
            stats['js_files'] += 1
            modified[rel] = src.encode('utf-8')

    if display_target is not None:
        cur = modified[display_target].decode('utf-8')
        if jsscan.DISPLAY_PATCH_MARKER not in cur:
            modified[display_target] = (cur + '\n' + jsscan.DISPLAY_PATCH + '\n').encode('utf-8')
            stats['display_patch'] = 1
    return modified, stats


def _iter_js(header):
    from . import asar
    for rel, entry in asar.iter_paths(header):
        if not rel.endswith(('.js', '.mjs', '.cjs')):
            continue
        if entry.get('unpacked') or 'offset' not in entry:
            continue
        yield rel, entry