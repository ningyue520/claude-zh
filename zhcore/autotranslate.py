"""Auto-translate new English UI strings through a local/remote LLM endpoint (Anthropic Messages compatible)."""
import json
import re
import urllib.request

from . import jsscan
from .catalog import load_cache, save_user_cache
from .winutil import data_dir

DEFAULT_CFG = {
    'auto_translate': True,
    'translate_endpoint': 'http://127.0.0.1:3425/v1/messages',
    'translate_api_key': 'magpie',
    'translate_model': 'workbuddy/deepseek-v4.1-flash',
    'translate_timeout_sec': 25,
    'translate_max_items': 120,
}

PH_RE = re.compile(r'\{\s*([A-Za-z_][A-Za-z0-9_]*)')
TAG_RE = re.compile(r'</?[A-Za-z][^>]*>')
PF_RE = re.compile(r'%(?:\d+\$)?[sdif@%]')
ICU_RE = re.compile(r'\{\s*\w+\s*,\s*(?:plural|select|selectordinal|number|date|time)\b')
CJK_RE = re.compile(r'[一-鿿]')


def load_config():
    cfg = dict(DEFAULT_CFG)
    p = data_dir() / 'config.json'
    if p.is_file():
        try:
            d = json.loads(p.read_text(encoding='utf-8'))
            for k in list(DEFAULT_CFG):
                if k in d:
                    cfg[k] = d[k]
        except Exception:
            pass
    else:
        try:
            p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')
        except Exception:
            pass
    return cfg


def _valid(src, dst):
    if dst is None:
        return True
    if not isinstance(dst, str) or not dst.strip():
        return False
    if set(PH_RE.findall(src)) != set(PH_RE.findall(dst)):
        return False
    if sorted(TAG_RE.findall(src)) != sorted(TAG_RE.findall(dst)):
        return False
    if src.count('\n') != dst.count('\n'):
        return False
    if sorted(PF_RE.findall(src)) != sorted(PF_RE.findall(dst)):
        return False
    if src.count('{') != dst.count('{') or src.count('}') != dst.count('}'):
        return False
    if len(ICU_RE.findall(src)) != len(ICU_RE.findall(dst)):
        return False
    return True


def _call(endpoint, api_key, model, items, timeout):
    prompt = ('把下面 JSON 数组中的每条英文文案翻译为简体中文。\n'
              '规则：\n'
              '1) 仅翻译用户可见的界面文案，语气自然、简洁，符合中文软件界面习惯。\n'
              '2) 品牌名、产品名、模型名（Claude、Claude Code、Claude Desktop、Haiku、Sonnet、Opus 等）、'
              '代码标识符、文件路径、URL、命令、快捷键、纯占位符模板保持原文并返回 null。\n'
              '3) 必须原样保留所有占位符（{name}、{count}、{0}、%s 等）、ICU 语法结构与关键字、HTML 标签与换行符。\n'
              '4) 不要添加引号或解释。\n'
              '5) 每个输入项必须对应一个输出项，输出 JSON 数组，每项形如 {"i":序号,"t":"译文或null"}，长度与输入一致。\n'
              '输入：' + json.dumps(items, ensure_ascii=False))
    body = json.dumps({'model': model, 'max_tokens': 3072,
                       'system': '你是软件界面本地化翻译引擎。只输出 JSON，不要任何解释。',
                       'messages': [{'role': 'user', 'content': prompt}],
                       'thinking': {'type': 'disabled'}}).encode('utf-8')
    req = urllib.request.Request(endpoint, data=body, headers={
        'content-type': 'application/json', 'x-api-key': api_key or '',
        'authorization': 'Bearer ' + (api_key or ''), 'anthropic-version': '2023-06-01'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        resp = json.loads(r.read().decode('utf-8'))
    text = ''.join(b.get('text', '') for b in resp.get('content', []) if b.get('type') == 'text')
    a, b = text.find('['), text.rfind(']')
    if a < 0 or b <= a:
        raise RuntimeError('no json array in response')
    arr = json.loads(text[a:b + 1])
    if not isinstance(arr, list) or len(arr) != len(items):
        raise RuntimeError('response size mismatch')
    out = {}
    for i, el in enumerate(arr):
        t = el.get('t') if isinstance(el, dict) else el
        src = items[i]
        if t is None:
            continue
        if isinstance(t, str) and _valid(src, t) and t.strip() and t != src:
            if CJK_RE.search(t) or not re.search(r'[A-Za-z]{2,}', t):
                out[src] = t.strip()
    return out


def auto_translate_texts(texts: list, log=None) -> dict:
    """Translate a list of distinct English strings. Returns {src: zh}. Failures are swallowed
    (returns whatever succeeded) so a missing gateway never blocks the patch."""
    cfg = load_config()
    learned = {}
    if not cfg.get('auto_translate', True):
        return learned
    cache = load_cache()
    todo = [t for t in dict.fromkeys(texts) if t not in cache and len(t) <= 600]
    todo = todo[:int(cfg.get('translate_max_items', 120))]
    if not todo:
        return learned
    endpoint = cfg.get('translate_endpoint') or DEFAULT_CFG['translate_endpoint']
    key = cfg.get('translate_api_key') or ''
    model = cfg.get('translate_model') or DEFAULT_CFG['translate_model']
    timeout = float(cfg.get('translate_timeout_sec', 25))
    # chunk
    chunks = []
    cur, size = [], 0
    for t in todo:
        if cur and (len(cur) >= 30 or size + len(t) > 1200):
            chunks.append(cur); cur = []; size = 0
        cur.append(t); size += len(t) + 4
    if cur:
        chunks.append(cur)
    for ci, chunk in enumerate(chunks):
        try:
            res = _call(endpoint, key, model, chunk, timeout)
            learned.update(res)
            if log:
                log(f'自动补译：第 {ci + 1}/{len(chunks)} 批，{len(res)}/{len(chunk)} 条成功')
        except Exception as e:
            if log:
                log(f'自动补译跳过：{type(e).__name__}: {str(e)[:120]}')
            break
    if learned:
        try:
            save_user_cache(learned)
        except Exception:
            pass
    return learned