"""Core patching engine: in-place localization of the official Claude Desktop MSIX install.

Safety model:
  * new asar/exe artifacts are built in a temp work dir and fully validated before anything is touched;
  * original trio is backed up to %LOCALAPPDATA%\\ClaudeZh\\backups\\<version> first;
  * replacement is rolled back automatically if any step or post-verification fails.
"""
import hashlib
import json
import os
import shutil
import struct
import time
import traceback
from pathlib import Path

from . import asar, catalog, autotranslate, winutil
from .winutil import data_dir, log

CLAUDE_PROC = 'claude.exe'


class PatchError(RuntimeError):
    pass


class ClaudeRunningError(PatchError):
    pass


# ---------------------------------------------------------------- paths & state

def state_path() -> Path:
    return data_dir() / 'state.json'


def backups_root() -> Path:
    p = data_dir() / 'backups'
    p.mkdir(parents=True, exist_ok=True)
    return p


def load_state():
    try:
        return json.loads(state_path().read_text(encoding='utf-8'))
    except Exception:
        return None


def save_state(st: dict):
    state_path().write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding='utf-8')


def paths_of(pkg_or_app):
    app = Path(pkg_or_app['install']) / 'app' if isinstance(pkg_or_app, dict) else Path(pkg_or_app)
    res = app / 'resources'
    return {'app': app, 'res': res, 'ion': res / 'ion-dist.asar',
            'app_asar': res / 'app.asar', 'exe': app / 'Claude.exe'}


def valid_asar(p: Path) -> bool:
    try:
        if not p.is_file() or p.stat().st_size < 4096:
            return False
        with open(p, 'rb') as f:
            head = f.read(16)
        if len(head) < 16:
            return False
        pickle_size, header_size = struct.unpack_from('<II', head, 0)
        return pickle_size == 4 and header_size > 0 and 8 + header_size <= p.stat().st_size
    except Exception:
        return False


def _read_header_hash(p: Path):
    with open(p, 'rb') as f:
        head = f.read(16)
        if len(head) < 16:
            raise PatchError(f'bad asar: {p}')
        pickup, hs = struct.unpack_from('<II', head, 0)
        if pickup != 4 or hs <= 0 or hs > 64 * 1024 * 1024:
            raise PatchError(f'bad asar header: {p}')
        f.seek(8)
        hp = f.read(hs)
    if len(hp) < 8:
        raise PatchError(f'bad asar pickle: {p}')
    hlen = struct.unpack_from('<i', hp, 4)[0]
    hstr = hp[8:8 + hlen].decode('utf-8')
    return asar.header_hash(hstr)


def _exe_hash_counts(exe_path: Path, hashes):
    data = exe_path.read_bytes()
    return {h: data.count(h.encode('ascii')) for h in hashes}


def verify_patched_files(fs, ion_hash: str, app_hash: str):
    """Return (ok, msg)."""
    errors = []
    for key, want in (('ion', ion_hash), ('app_asar', app_hash)):
        p = fs[key]
        if not valid_asar(p):
            errors.append(f'{p.name} invalid')
            continue
        try:
            got = _read_header_hash(p)
        except Exception as e:
            errors.append(f'{p.name} header unreadable: {e}')
            continue
        if got != want:
            errors.append(f'{p.name} header hash mismatch')
    try:
        counts = _exe_hash_counts(fs['exe'], [ion_hash, app_hash])
        if counts.get(ion_hash) != 1 or counts.get(app_hash) != 1:
            errors.append(f'exe hash slots not unique: {counts}')
    except Exception as e:
        errors.append(f'exe unreadable: {e}')
    return (not errors), '; '.join(errors)


def is_healthy_state(pkg, fs, st):
    if not st:
        return False, 'no state'
    if st.get('version') != pkg['version'] or st.get('package_full_name') not in (None, pkg['full']):
        return False, 'version changed'
    for key in ('ion', 'app_asar', 'exe'):
        p = fs[key]
        try:
            s = p.stat()
        except Exception:
            return False, f'missing {p.name}'
        if st.get(key + '_size') != s.st_size or st.get(key + '_mtime_ns') != s.st_mtime_ns:
            return False, f'{p.name} changed on disk'
    return verify_patched_files(fs, st['ion_header_hash'], st['app_asar_header_hash'])


def get_status(target_app=None):
    """Overall status for GUI/CLI."""
    pkg = None
    if target_app is None:
        pkg = winutil.get_package()
        if not pkg:
            return {'installed': False, 'message': '未检测到 Claude Desktop（MSIX）'}
        fs = paths_of(pkg)
    else:
        fs = paths_of(target_app)
        version_file = fs['app'] / 'version'
        pkg = {'full': None, 'install': fs['app'].parent, 'version': '0.0.0-test',
               'family': ''}
    st = load_state()
    healthy_ok, healthy_msg = (False, '')
    damaged = not (valid_asar(fs['ion']) and valid_asar(fs['app_asar']) and fs['exe'].is_file())
    patched = False
    if not damaged and st:
        patched, pmsg = is_healthy_state(pkg, fs, st)
        healthy_msg = pmsg
    running = winutil.claude_running()
    return {'installed': True, 'package': pkg, 'paths': {k: str(v) for k, v in fs.items()},
            'running': running, 'damaged': damaged, 'patched': bool(patched),
            'state': st, 'message': healthy_msg}


# ---------------------------------------------------------------- backup

def _plain_copy(src: Path, dst: Path):
    """Byte copy that never inherits EFS encryption from the source file."""
    if dst.exists():
        try:
            dst.chmod(0o666)
        except Exception:
            pass
    with open(src, 'rb') as fi, open(dst, 'wb') as fo:
        while True:
            b = fi.read(8 * 1024 * 1024)
            if not b:
                break
            fo.write(b)


def backup_dir(version: str) -> Path:
    safe = ''.join(ch for ch in version if ch.isalnum() or ch in '._-') or 'unknown'
    return backups_root() / safe


def _verify_trio(res_files: dict, exe_file: Path):
    """Check that exe embeds the header hashes of the given asars — proves a coherent original set."""
    try:
        h1 = _read_header_hash(res_files['app.asar'])
        h2 = _read_header_hash(res_files['ion-dist.asar'])
        data = Path(exe_file).read_bytes()
        return data.count(h1.encode('ascii')) == 1 and data.count(h2.encode('ascii')) == 1, h1, h2
    except Exception:
        return False, None, None


def ensure_backup(fs, version: str):
    """Create pristine backup for `version` if missing. Prefer installer's own backup if coherent."""
    bdir = backup_dir(version)
    man = bdir / 'manifest.json'
    if man.is_file():
        try:
            m = json.loads(man.read_text(encoding='utf-8'))
            ok = all((bdir / n).is_file() and (bdir / n).stat().st_size == m['sizes'][n]
                     for n in ('app.asar', 'ion-dist.asar', 'Claude.exe'))
            if ok:
                return bdir, False
        except Exception:
            pass
    # candidate: old installer backup inside resources/.zh-cn-backups
    src = None
    old_root = fs['res'] / '.zh-cn-backups'
    if old_root.is_dir():
        cands = []
        for b in old_root.iterdir():
            if not b.is_dir():
                continue
            files = {'app.asar': b / 'app.asar', 'ion-dist.asar': b / 'ion-dist.asar'}
            exe = b / '_app' / 'Claude.exe'
            if all(p.is_file() for p in list(files.values()) + [exe]):
                ok, _, _ = _verify_trio(files, exe)
                if ok:
                    cands.append((b.stat().st_mtime, b, files, exe))
        if cands:
            cands.sort(key=lambda x: x[0], reverse=True)
            _, b, files, exe = cands[0]
            src = {'app.asar': files['app.asar'], 'ion-dist.asar': files['ion-dist.asar'], 'Claude.exe': exe}
    if src is None:
        src = {'app.asar': fs['app_asar'], 'ion-dist.asar': fs['ion'], 'Claude.exe': fs['exe']}
    if bdir.exists():
        shutil.rmtree(bdir, ignore_errors=True)
    bdir.mkdir(parents=True, exist_ok=True)
    sizes = {}
    hashes = {}
    for name, s in src.items():
        dst = bdir / name
        _plain_copy(s, dst)
        sizes[name] = dst.stat().st_size
        hashes[name] = asar.sha256_file(dst)
    man.write_text(json.dumps({'version': version, 'created_at': time.strftime('%Y-%m-%d %H:%M:%S'),
                               'sizes': sizes, 'sha256': hashes,
                               'source': 'installer-backup' if src['app.asar'].parent != fs['res'] else 'filesystem'},
                              ensure_ascii=False, indent=1), encoding='utf-8')
    log(f'backup created: {bdir} ({", ".join(sizes)})')
    return bdir, True


# ---------------------------------------------------------------- build artifacts

def _compact(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def _find_main_catalog(header, kind: str, explicit: str = '') -> str:
    rels = [r for r, e in asar.iter_paths(header) if not e.get('unpacked') and 'offset' in e]
    if explicit and explicit in rels:
        return explicit
    # prefer the shortest path ending with the target name (the main catalog, not nested ones)
    cands = []
    for r in rels:
        if kind == 'ion' and r.endswith('en-US.json') and '/dynamic/' not in r and '/statsig/' not in r and '/frame-shell/' not in r:
            cands.append(r)
        if kind == 'app' and r.endswith('resources/i18n/en-US.json'):
            cands.append(r)
    if not cands:
        raise PatchError(f'找不到语言词库（{kind} 的 en-US.json）——Claude 结构可能已变化')
    cands.sort(key=lambda r: (r.count('/'), len(r)))
    return cands[0]


def _sibling(rel_en: str, name: str) -> str:
    base = rel_en.rsplit('/', 1)[0]
    return f'{base}/{name}' if base else name


def build_artifacts(fs, workdir: Path, translate=True, progress=None):
    """Build patched ion-dist.asar / app.asar / Claude.exe in `workdir`. Returns dict info."""

    def say(msg):
        log(msg)
        if progress:
            try:
                progress(msg)
            except Exception:
                pass

    workdir.mkdir(parents=True, exist_ok=True)
    stats = {'js': {}, 'frontend': {}, 'app': {}}

    # ---------- read ion-dist.asar
    say('读取前端资源 ion-dist.asar …')
    ion_path = fs['ion']
    ion_data = ion_path.read_bytes()
    ion_hs, ion_hstr, ion_hdr = asar.read_header(ion_data, ion_path)
    ion_en_rel = _find_main_catalog(ion_hdr, 'ion')
    say(f'定位前端词库：{ion_en_rel}')
    try:
        ion_en = json.loads(asar.read_entry(ion_data, ion_hs, ion_hdr, ion_en_rel))
    except Exception as e:
        raise PatchError(f'前端词库解析失败：{e}')

    # ---------- read app.asar
    say('读取主进程资源 app.asar …')
    app_path = fs['app_asar']
    app_data = app_path.read_bytes()
    app_hs, app_hstr, app_hdr = asar.read_header(app_data, app_path)
    app_en_rel = _find_main_catalog(app_hdr, 'app')
    say(f'定位壳层词库：{app_en_rel}')
    try:
        app_en = json.loads(asar.read_entry(app_data, app_hs, app_hdr, app_en_rel))
    except Exception as e:
        raise PatchError(f'壳层词库解析失败：{e}')

    # ---------- merge dictionaries
    say('合并中文词库 …')
    zhh = {}
    rel_zhh = _sibling(app_en_rel, 'zh-Hans.json')
    if asar.has_entry(app_hdr, rel_zhh):
        try:
            zhh = json.loads(asar.read_entry(app_data, app_hs, app_hdr, rel_zhh))
        except Exception:
            zhh = {}
    ion_out, ion_stats = catalog.translate_catalog(ion_en, 'frontend')
    app_out, app_stats = catalog.translate_catalog(app_en, 'app', zhh=zhh)
    stats['frontend'] = {k: v for k, v in ion_stats.items() if k != 'remaining'}
    stats['app'] = {k: v for k, v in app_stats.items() if k != 'remaining'}

    # ---------- auto translate new/unknown English strings
    missing = list(dict.fromkeys(
        [v for _, v in ion_stats['remaining']] + [v for _, v in app_stats['remaining']]))
    if missing and translate:
        say(f'发现 {len(missing)} 条未收录英文文案，尝试自动补译 …')
        learned = autotranslate.auto_translate_texts(missing, log=lambda m: say(m))
        if learned:
            catalog.apply_extra_translations(ion_out, ion_stats['remaining'], learned)
            catalog.apply_extra_translations(app_out, app_stats['remaining'], learned)
        left_f = sum(1 for k, v in ion_out.items() if catalog.jsscan.is_eng(v))
        left_a = sum(1 for k, v in app_out.items() if catalog.jsscan.is_eng(v))
        say(f'自动补译完成；剩余英文条目：前端 {left_f}，壳层 {left_a}')
    elif missing:
        say(f'跳过自动补译；剩余英文条目：前端 {ion_stats["remaining"] and sum(1 for k, v in ion_out.items() if catalog.jsscan.is_eng(v))}')

    # ---------- ion replacements
    ion_rep = {ion_en_rel: _compact(ion_out)}
    ion_add = {}
    zh_rel = _sibling(ion_en_rel, 'zh-CN.json')
    if asar.has_entry(ion_hdr, zh_rel):
        ion_rep[zh_rel] = _compact(ion_out)
    else:
        ion_add[zh_rel] = _compact(ion_out)

    packs = catalog.load_packs()
    for subdir, pack in (('i18n/dynamic', packs.get('dynamic') or {}),
                         ('i18n/statsig', packs.get('statsig') or {})):
        en_sub = f'{subdir}/en-US.json'
        zh_sub = f'{subdir}/zh-CN.json'
        if asar.has_entry(ion_hdr, en_sub):
            try:
                sub_en = json.loads(asar.read_entry(ion_data, ion_hs, ion_hdr, en_sub))
            except Exception:
                sub_en = {}
            sub_out = dict(sub_en)
            for k, v in pack.items():
                if isinstance(v, str) and v.strip():
                    sub_out[k] = v
            payload = _compact(sub_out)
        elif pack:
            payload = _compact(pack)
        else:
            continue
        if asar.has_entry(ion_hdr, zh_sub):
            ion_rep[zh_sub] = payload
        else:
            ion_add[zh_sub] = payload

    say('替换前端 JS 硬编码文案与语言白名单 …')
    js_mod, js_stats = catalog.patch_js_entries(ion_data, ion_hs, ion_hdr, progress=say)
    ion_rep.update(js_mod)
    stats['js'] = js_stats
    say(f'JS：{js_stats["js_files"]} 个文件，白名单 {js_stats["whitelist"]} 处，硬编码 {js_stats["hardcoded"]} 处，'
        f'属性 {js_stats["attr"]} 处，JSX {js_stats["jsx"]} 处')

    tmp_ion = workdir / 'ion-dist.asar'
    say('重建 ion-dist.asar …')
    old_ion, new_ion, size_ion = asar.rebuild(ion_path, ion_rep, ion_add, tmp_ion)

    # ---------- app replacements
    app_rep = {app_en_rel: _compact(app_out)}
    app_add = {}
    app_zh_rel = _sibling(app_en_rel, 'zh-CN.json')
    if asar.has_entry(app_hdr, app_zh_rel):
        app_rep[app_zh_rel] = _compact(app_out)
    else:
        app_add[app_zh_rel] = _compact(app_out)
    tmp_app = workdir / 'app.asar'
    say('重建 app.asar …')
    old_app, new_app, size_app = asar.rebuild(app_path, app_rep, app_add, tmp_app)

    # ---------- exe
    say('修补 Claude.exe 的 asar 完整性哈希槽 …')
    exe_data = bytearray(fs['exe'].read_bytes())
    asar.patch_exe_hash_bytes(exe_data, old_ion, new_ion)
    asar.patch_exe_hash_bytes(exe_data, old_app, new_app)
    tmp_exe = workdir / 'Claude.exe'
    with open(tmp_exe, 'wb') as f:
        f.write(exe_data)
    del exe_data

    # ---------- validate artifacts
    say('校验新产物 …')
    for p, want in ((tmp_ion, new_ion), (tmp_app, new_app)):
        d = p.read_bytes()
        _hs, _hstr, hdr = asar.read_header(d, p)
        if asar.header_hash(_hstr) != want:
            raise PatchError(f'{p.name} 头哈希校验失败')
    eb = tmp_exe.read_bytes()
    if eb.count(new_ion.encode('ascii')) != 1 or eb.count(new_app.encode('ascii')) != 1:
        raise PatchError('Claude.exe 哈希槽校验失败')
    # sanity: JSON entries parse
    for p, rel, new_hash in ((tmp_ion, ion_en_rel, new_ion), (tmp_app, app_en_rel, new_app)):
        d = p.read_bytes()
        hs2, _hs2, hdr2 = asar.read_header(d, p)
        if _read_header_hash(p) != new_hash:
            raise PatchError(f'{p.name} 回读哈希不一致')
        json.loads(asar.read_entry(d, hs2, hdr2, rel))

    info = {'tmp_ion': tmp_ion, 'tmp_app': tmp_app, 'tmp_exe': tmp_exe,
            'old_ion': old_ion, 'new_ion': new_ion, 'old_app': old_app, 'new_app': new_app,
            'size_ion': size_ion, 'size_app': size_app, 'stats': stats}
    return info


# ---------------------------------------------------------------- apply / restore

def _replace_with_retry(src: Path, dst: Path, tries=6):
    last = None
    for i in range(tries):
        try:
            try:
                os.replace(src, dst)
            except OSError:
                # same-volume rename may fail on EFS/other edge cases; fall back to copy-over
                shutil.copyfile(src, dst)
                try:
                    src.unlink()
                except Exception:
                    pass
            return
        except Exception as e:
            last = e
            time.sleep(0.6 * (i + 1))
    raise PatchError(f'替换 {dst.name} 失败：{last}')


def _restore_files(fs, bdir: Path):
    for name, key in (('ion-dist.asar', 'ion'), ('app.asar', 'app_asar'), ('Claude.exe', 'exe')):
        with open(bdir / name, 'rb') as fi, open(fs[key], 'wb') as fo:
            while True:
                b = fi.read(8 * 1024 * 1024)
                if not b:
                    break
                fo.write(b)


def _set_locale_configs(log_cb=None):
    """Best-effort: make sure 3p desktop config locale is zh-CN. Never fatal."""
    lp = Path(os.environ.get('LOCALAPPDATA', '')) / 'Claude-3p' / 'config.json'
    try:
        if lp.is_file():
            d = json.loads(lp.read_text(encoding='utf-8'))
            if d.get('locale') != 'zh-CN':
                d['locale'] = 'zh-CN'
                tmp = lp.with_name('config.json.claudezh-tmp')
                tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding='utf-8')
                os.replace(tmp, lp)
                if log_cb:
                    log_cb('已将 Claude 配置 locale 设为 zh-CN')
    except Exception as e:
        if log_cb:
            log_cb(f'写入 locale 配置跳过：{e}')


def _acquire_lock():
    lock = data_dir() / 'patch.lock'
    for _ in range(2):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return lock
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 1800:
                    lock.unlink()
                    continue
            except Exception:
                pass
            raise PatchError('已有另一个汉化进程在运行，请稍后再试')
    raise PatchError('无法获取补丁锁')


def _release_lock(lock):
    try:
        lock.unlink()
    except Exception:
        pass


def _is_writable_file(p: Path) -> bool:
    try:
        with open(p, 'r+b'):
            return True
    except Exception:
        return False


def _is_writable_dir(p: Path) -> bool:
    try:
        t = p / '.claudezh_write_test'
        t.write_bytes(b'x')
        t.unlink()
        return True
    except Exception:
        return False


def ensure_write_access(fs, say=None):
    """Grant Administrators full control over the package app folder when MSIX ACLs block writes
    (needed after an update re-extracts the package under TrustedInstaller ACLs)."""
    need = (not _is_writable_file(fs['ion']) or not _is_writable_file(fs['app_asar'])
            or not _is_writable_file(fs['exe']) or not _is_writable_dir(fs['res']))
    if not need:
        return
    if not winutil.is_admin():
        raise PatchError('没有写入 Claude 安装目录的权限，请以管理员身份运行（汉化助手会自动请求管理员权限）')
    if say:
        say('获取 Claude 安装目录写入权限（takeown/icacls）…')
    app_dir = str(fs['app'])
    winutil.run([winutil.sys32('takeown.exe'), '/F', app_dir, '/A', '/R', '/D', 'Y'], timeout=120)
    winutil.run([winutil.sys32('icacls.exe'), app_dir, '/grant', '*S-1-5-32-544:(OI)(CI)F', '/T', '/C'], timeout=180)
    if not (_is_writable_file(fs['ion']) and _is_writable_file(fs['app_asar']) and _is_writable_file(fs['exe'])
            and _is_writable_dir(fs['res'])):
        raise PatchError('无法获得 Claude 安装目录的写入权限')


def patch(target_app=None, progress=None, translate=True, wait_running_sec=0, force=False):
    """Run the full patch. `target_app` is for testing on a sandbox copy of the app dir."""
    say_log = []

    def say(msg):
        say_log.append(msg)
        log(msg)
        if progress:
            try:
                progress(msg)
            except Exception:
                pass

    lock = _acquire_lock()
    workdir = data_dir() / 'work'
    try:
        if target_app is None:
            pkg = winutil.get_package()
            if not pkg:
                raise PatchError('未检测到 Claude Desktop（MSIX 包未安装）')
            fs = paths_of(pkg)
            version = pkg['version']
            if winutil.claude_running():
                if wait_running_sec and wait_running_sec > 0:
                    say(f'Claude 正在运行，等待退出（最多 {wait_running_sec}s）…')
                    deadline = time.time() + wait_running_sec
                    while time.time() < deadline and winutil.claude_running():
                        time.sleep(2)
                    if winutil.claude_running():
                        raise ClaudeRunningError('Claude 正在运行，无法替换文件；请退出 Claude 后重试')
                else:
                    raise ClaudeRunningError('Claude 正在运行，请先完全退出 Claude 再执行汉化')
        else:
            fs = paths_of(target_app)
            pkg = {'full': None, 'install': fs['app'].parent, 'version': '0.0.0-test', 'family': ''}
            version = pkg['version']

        # quick path: already healthy
        st = load_state()
        if st and not force and (target_app is None or st.get('version') == version):
            ok, why = is_healthy_state(pkg, fs, st)
            if ok:
                say('当前版本已汉化且校验通过，无需重复操作')
                return {'ok': True, 'already': True, 'version': version, 'state': st}

        if not (valid_asar(fs['ion']) and valid_asar(fs['app_asar']) and fs['exe'].is_file()):
            raise PatchError('官方文件不完整或已损坏，请使用“恢复官方原版”或重装 Claude')

        ensure_write_access(fs, say)

        # backup pristine files first
        say('备份官方原版文件 …')
        bdir, created = ensure_backup(fs, version)
        say(f'备份目录：{bdir}' + ('（新建）' if created else '（已存在）'))

        # build artifacts
        if workdir.exists():
            shutil.rmtree(workdir, ignore_errors=True)
        workdir.mkdir(parents=True, exist_ok=True)
        info = build_artifacts(fs, workdir, translate=translate, progress=progress)

        # snapshot hashes before replacement
        replaced = []
        try:
            say('写入新文件（atomically 并保留回滚）…')
            for name, key in (('ion-dist.asar', 'ion'), ('app.asar', 'app_asar'), ('Claude.exe', 'exe')):
                src = workdir / name
                dst_key = key
                # copy into same-dir temp then replace to avoid cross-device issues
                staging = fs[key].with_name(fs[key].name + '.claudezh-new')
                shutil.copyfile(src, staging)
                _replace_with_retry(staging, fs[key])
                replaced.append(key)
            # verify live files
            say('回读校验 …')
            ok, why = verify_patched_files(fs, info['new_ion'], info['new_app'])
            if not ok:
                raise PatchError(f'写入后校验失败：{why}')
        except Exception:
            log('patch apply failed, rolling back:\n' + traceback.format_exc())
            try:
                _restore_files(fs, bdir)
                say('已自动回滚到原版文件')
            except Exception as e:
                log(f'ROLLBACK FAILED: {e}')
            raise

        # write state
        st = {'version': version, 'package_full_name': pkg.get('full'),
              'patched_at': time.strftime('%Y-%m-%d %H:%M:%S'),
              'ion_header_hash': info['new_ion'], 'app_asar_header_hash': info['new_app'],
              'old_ion_hash': info['old_ion'], 'old_app_hash': info['old_app'],
              'stats': {'frontend': info['stats']['frontend'], 'app': info['stats']['app'],
                        'js': info['stats']['js']}}
        for key, p in (('ion', fs['ion']), ('app_asar', fs['app_asar']), ('exe', fs['exe'])):
            s = p.stat()
            st[key + '_size'] = s.st_size
            st[key + '_mtime_ns'] = s.st_mtime_ns
            st[key + '_sha256'] = asar.sha256_file(p)
        save_state(st)
        _set_locale_configs(log_cb=say)

        # cleanup temp work dir & old backups
        shutil.rmtree(workdir, ignore_errors=True)
        try:
            keep = bdir.name
            for b in backups_root().iterdir():
                if b.is_dir() and b.name != keep:
                    shutil.rmtree(b, ignore_errors=True)
        except Exception:
            pass
        say(f'汉化完成：Claude {version}（前端中文 {info["stats"]["frontend"].get("entries")} 条 / 壳层 {info["stats"]["app"].get("entries")} 条）')
        return {'ok': True, 'already': False, 'version': version, 'state': st, 'log': say_log}
    finally:
        _release_lock(lock)


def restore_official(target_app=None, progress=None):
    """Restore the original app.asar/ion-dist.asar/Claude.exe from backup and clear state."""
    def say(msg):
        log(msg)
        if progress:
            try:
                progress(msg)
            except Exception:
                pass
    lock = _acquire_lock()
    try:
        if target_app is None:
            pkg = winutil.get_package()
            if not pkg:
                raise PatchError('未检测到 Claude Desktop（MSIX 包未安装）')
            fs = paths_of(pkg)
            version = pkg['version']
            if winutil.claude_running():
                raise ClaudeRunningError('Claude 正在运行，请先完全退出 Claude 再恢复官方原版')
        else:
            fs = paths_of(target_app)
            version = '0.0.0-test'
        bdir = backup_dir(version)
        if not (bdir / 'manifest.json').is_file():
            st = load_state()
            cand = backup_dir((st or {}).get('version') or '')
            if (cand / 'manifest.json').is_file():
                bdir = cand
        if not (bdir / 'manifest.json').is_file():
            raise PatchError('未找到可用的原版备份，无法恢复')
        man = json.loads((bdir / 'manifest.json').read_text(encoding='utf-8'))
        # verify backup integrity
        for n, h in man['sha256'].items():
            if not (bdir / n).is_file() or asar.sha256_file(bdir / n) != h:
                raise PatchError(f'原版备份文件校验失败：{n}')
        ensure_write_access(fs, say)
        say('恢复官方原版文件 …')
        for name, key in (('ion-dist.asar', 'ion'), ('app.asar', 'app_asar'), ('Claude.exe', 'exe')):
            staging = fs[key].with_name(fs[key].name + '.claudezh-restore')
            shutil.copyfile(bdir / name, staging)
            _replace_with_retry(staging, fs[key])
        ok = _verify_trio({'app.asar': fs['app_asar'], 'ion-dist.asar': fs['ion']}, fs['exe'])[0]
        if not ok:
            raise PatchError('恢复后校验失败')
        try:
            cur = load_state()
            if cur and target_app is None and cur.get('version') == version:
                state_path().unlink()
        except Exception:
            pass
        say('已恢复官方原版')
        return {'ok': True}
    finally:
        _release_lock(lock)