"""Toggle Claude Desktop auto-updates.

Claude Desktop reads `disableAutoUpdates` from:
  1. the applied third-party config-library document (Claude-3p\\configLibrary\\<appliedId>.json), and
  2. the managed policy registry value HKCU\\Software\\Policies\\Claude\\disableAutoUpdates (DWORD).

Writing both keeps the switch effective even if Claude rewrites its config library.
"""
import json
import os
import time
from pathlib import Path

from .winutil import data_dir, log

POLICY_SUBKEY = r'Software\Policies\Claude'
POLICY_VALUE = 'disableAutoUpdates'


# ---------------------------------------------------------------- registry policy

def _policy_read():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, POLICY_SUBKEY) as k:
            v, _t = winreg.QueryValueEx(k, POLICY_VALUE)
            try:
                return bool(int(v))
            except Exception:
                return str(v).strip().lower() in ('1', 'true', 'yes')
    except FileNotFoundError:
        return False
    except Exception:
        return False


def _policy_write(disabled: bool):
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, POLICY_SUBKEY) as k:
        if disabled:
            winreg.SetValueEx(k, POLICY_VALUE, 0, winreg.REG_DWORD, 1)
        else:
            try:
                winreg.DeleteValue(k, POLICY_VALUE)
            except FileNotFoundError:
                pass


# ---------------------------------------------------------------- config library

def _candidate_library_dirs():
    local = Path(os.environ.get('LOCALAPPDATA', ''))
    roaming = Path(os.environ.get('APPDATA', ''))
    cands = []
    if local:
        cands.append(local / 'Claude-3p' / 'configLibrary')
    if roaming:
        cands.append(roaming / 'Claude-3p' / 'configLibrary')
    # MSIX packaged LocalCache variants (if the app runs fully packaged)
    try:
        from . import winutil
        pkg = winutil.get_package()
        if pkg and pkg.get('family') and local:
            cands.append(local / 'Packages' / pkg['family'] / 'LocalCache' / 'Local' / 'Claude-3p' / 'configLibrary')
            cands.append(local / 'Packages' / pkg['family'] / 'LocalCache' / 'Roaming' / 'Claude-3p' / 'configLibrary')
    except Exception:
        pass
    # de-dup, keep only existing dirs
    seen = set(); out = []
    for c in cands:
        try:
            rp = c.resolve()
        except Exception:
            rp = c
        if rp in seen or not c.is_dir():
            continue
        seen.add(rp); out.append(c)
    return out


def _load_json(p: Path):
    return json.loads(p.read_text(encoding='utf-8-sig'))


def _save_json(p: Path, obj):
    tmp = p.with_name(p.name + '.claudezh-tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, p)


def _is_third_party_config(cfg: dict) -> bool:
    if not isinstance(cfg, dict):
        return False
    keys = ('inferenceProvider', 'inferenceGatewayBaseUrl', 'inferenceCredentialKind',
            'inferenceGatewayApiKey', 'custom3p', 'gateway')
    return any(k in cfg for k in keys)


def _library_entries():
    """Yield (config_path, meta_path, applied_id, is_3p) for each config library found."""
    for d in _candidate_library_dirs():
        meta_path = d / '_meta.json'
        if not meta_path.is_file():
            continue
        try:
            meta = _load_json(meta_path)
            applied = str(meta.get('appliedId') or '').strip()
        except Exception:
            continue
        if not applied:
            continue
        cfg_path = d / f'{applied}.json'
        if not cfg_path.is_file():
            continue
        try:
            cfg = _load_json(cfg_path)
        except Exception:
            continue
        yield cfg_path, meta_path, applied, _is_third_party_config(cfg), cfg


def get_status():
    cfg_disabled = False
    libs = []
    for cfg_path, _meta, _applied, is3p, cfg in _library_entries():
        if not is3p:
            continue
        flag = cfg.get('disableAutoUpdates') is True
        cfg_disabled = cfg_disabled or flag
        libs.append({'path': str(cfg_path), 'disableAutoUpdates': bool(flag)})
    policy = _policy_read()
    return {
        'disabled': bool(cfg_disabled or policy),
        'config_disabled': bool(cfg_disabled),
        'policy_disabled': bool(policy),
        'libraries': libs,
    }


def set_disabled(disabled: bool, log_cb=None):
    """Enable/disable Claude Desktop auto-updates. Returns (status_dict, messages)."""
    disabled = bool(disabled)
    msgs = []
    lib_hits = 0
    for cfg_path, meta_path, applied, is3p, cfg in list(_library_entries()):
        if not is3p:
            continue
        cur = cfg.get('disableAutoUpdates')
        if disabled:
            if cur is not True:
                cfg['disableAutoUpdates'] = True
                _save_json(cfg_path, cfg)
                msgs.append(f'已写入配置库：{cfg_path.name}  disableAutoUpdates = true')
            else:
                msgs.append(f'配置库已是关闭状态：{cfg_path.name}')
        else:
            if 'disableAutoUpdates' in cfg:
                cfg['disableAutoUpdates'] = False
                _save_json(cfg_path, cfg)
                msgs.append(f'已写入配置库：{cfg_path.name}  disableAutoUpdates = false')
            else:
                msgs.append(f'配置库已是开启状态：{cfg_path.name}')
        # make sure _meta.json keeps an entry for this applied id (Claude expects it)
        try:
            meta = _load_json(meta_path)
            entries = meta.get('entries') or []
            if not any(isinstance(e, dict) and e.get('id') == applied for e in entries):
                entries.append({'id': applied, 'name': 'Default'})
                meta['entries'] = entries
                _save_json(meta_path, meta)
        except Exception:
            pass
        lib_hits += 1

    try:
        _policy_write(disabled)
        msgs.append('已写入系统策略：HKCU\\Software\\Policies\\Claude\\disableAutoUpdates = %d' % (1 if disabled else 0)
                    if disabled else '已移除系统策略：HKCU\\Software\\Policies\\Claude\\disableAutoUpdates')
    except Exception as e:
        msgs.append(f'写入系统策略失败（不影响配置库方式）：{e}')

    if lib_hits == 0:
        msgs.append('未发现 Claude-3p 配置库，仅使用系统策略方式')
    if log_cb:
        for m in msgs:
            try:
                log_cb(m)
            except Exception:
                pass
    log('set_disabled(%s): %s' % (disabled, ' | '.join(msgs)))
    return get_status(), msgs


def toggle(log_cb=None):
    st = get_status()
    return set_disabled(not st['disabled'], log_cb=log_cb)