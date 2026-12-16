"""Small JS string scanner + UI text helpers."""
import re

CJK_RE = re.compile(r'[\u4e00-\u9fff]')
ENG_RE = re.compile(r'[A-Za-z]')
ATTR_RE_BEFORE = re.compile(
    r'(?:children|placeholder|title|aria-label|ariaLabel|aria-description|label|heading|message|alt|'
    r'helperText|subtitle|emptyText|errorText|confirmText|cancelText|prompt|headerTitle|dialogTitle|'
    r'buttonLabel|displayName|nameLabel|tooltip)\s*:\s*$')
JSX_TEXT_RE = re.compile(r'>\s*([^<>{}]{2,160}?)\s*<')
WHITELIST_RE = re.compile(
    r'(\["en-US","de-DE","fr-FR","ko-KR","ja-JP","es-419","es-ES","it-IT","hi-IN","pt-BR","id-ID")'
    r'((?:,"zh-(?:CN|TW|HK)")*)\]')

DISPLAY_PATCH_MARKER = '__claudeZhLabelPatch'
DISPLAY_PATCH = (
    ';(()=>{const e=Intl.DisplayNames&&Intl.DisplayNames.prototype;if(!e||e.'
    '__claudeZhLabelPatch)return;const n=e.of;e.of=function(e){const t=String(e);'
    'return t==="zh-CN"?"简体中文":t==="zh-HK"?"繁體中文（香港）":t==="zh-TW"?"繁體中文（台灣）":'
    'n.call(this,e)},Object.defineProperty(e,"__claudeZhLabelPatch",{value:!0})})();'
)

# Lowercase technical-looking single tokens that must never be replaced even if they appear in a dictionary
TECH_BLACKLIST = {'true', 'false', 'null', 'undefined', 'error', 'warning', 'info', 'debug', 'success',
                  'string', 'number', 'boolean', 'object', 'array', 'function', 'symbol', 'default',
                  'none', 'auto', 'copy', 'paste', 'cut', 'open', 'close', 'save', 'cancel', 'ok'}


def is_eng(s) -> bool:
    return isinstance(s, str) and bool(ENG_RE.search(s)) and not CJK_RE.search(s)


def extract_strings(src: str):
    """Returns list of (start, end, raw_inner, quote) for string literals."""
    i = 0
    n = len(src)
    out = []
    while i < n:
        c = src[i]
        if c == '/' and i + 1 < n:
            nx = src[i + 1]
            if nx == '/':
                j = src.find('\n', i)
                i = n if j < 0 else j + 1
                continue
            if nx == '*':
                j = src.find('*/', i + 2)
                i = n if j < 0 else j + 2
                continue
        if c in ('"', "'", '`'):
            q = c
            j = i + 1
            buf = []
            while j < n:
                ch = src[j]
                if ch == '\\' and j + 1 < n:
                    buf.append(ch)
                    buf.append(src[j + 1])
                    j += 2
                    continue
                if ch == q:
                    break
                buf.append(ch)
                j += 1
            if j < n and j - i < 800:
                out.append((i + 1, j, ''.join(buf), q))
            i = j + 1
            continue
        i += 1
    return out


def _unescape(raw: str) -> str:
    # only used for dictionary lookup; cheap unescape of common sequences
    if '\\' not in raw:
        return raw
    try:
        return raw.encode('utf-8').decode('unicode_escape')
    except Exception:
        return raw


def safe_literal_for_replace(raw: str) -> bool:
    """Guard against replacing code identifiers/technical strings."""
    if not raw or len(raw) > 320:
        return False
    if CJK_RE.search(raw):
        return False
    if not ENG_RE.search(raw):
        return False
    if re.search(r'https?://|www\.|mailto:|@[a-z0-9-]+\.[a-z]{2,}|\.(?:js|json|css|png|svg|html|ts|tsx|mjs|cjs)\b', raw, re.I):
        return False
    if raw.lower() in TECH_BLACKLIST:
        return False
    # pure single lowercase token / path / identifier-looking
    if re.fullmatch(r'[a-z0-9_$.\-/]+', raw):
        return False
    if re.fullmatch(r'[A-Za-z0-9_$.\-/]+', raw) and ' ' not in raw and '-' not in raw and '_' not in raw:
        # single token: allow only Capitalized word (labels like Save, Retry, Settings)
        return bool(re.fullmatch(r'[A-Z][A-Za-z]{1,24}', raw))
    if raw.startswith(('.', '#', '/', '--', '@')) and ' ' not in raw:
        return False
    if '/' in raw and ' ' not in raw:
        return False
    return True


def escape_for_quote(tr: str, q: str) -> str:
    s = tr.replace('\\', '\\\\').replace('\r', '\\r').replace('\n', '\\n')
    if q == "'":
        s = s.replace("'", "\\'")
    elif q == '"':
        s = s.replace('"', '\\"')
    return s