#!/usr/bin/env python
"""Command line entry: also used by the event-triggered scheduled task (--auto)."""
import argparse
import json
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from zhcore import autotask, patcher, updater, winutil  # noqa: E402
from zhcore.winutil import log  # noqa: E402


def _print_status():
    st = patcher.get_status()
    if not st.get('installed'):
        print(json.dumps({'installed': False}, ensure_ascii=False))
        return 0
    ts = autotask.status()
    out = {
        'installed': True,
        'version': st['package']['version'],
        'package': st['package']['full'],
        'running': st['running'],
        'damaged': st['damaged'],
        'patched': st['patched'],
        'detail': st['message'],
        'auto_task': ts['exists'],
        'auto_updates_disabled': updater.get_status().get('disabled', False),
        'last_patch': (st.get('state') or {}).get('patched_at'),
        'stats': (st.get('state') or {}).get('stats'),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _print_progress(msg):
    try:
        print(msg, flush=True)
    except Exception:
        pass


def _auto():
    """Scheduled-task entry: silent, no console (pythonw)."""
    log('auto run start')
    try:
        pkg = winutil.get_package()
        if not pkg:
            log('auto: Claude package not found')
            return 0
        st = patcher.get_status()
        if st.get('patched'):
            log('auto: already patched, nothing to do')
            return 0
        res = patcher.patch(translate=True, wait_running_sec=300, progress=None)
        log('auto: patch ok version=%s already=%s' % (res.get('version'), res.get('already')))
        return 0
    except Exception as e:
        tb = traceback.format_exc()
        log('auto: FAILED %s\n%s' % (e, tb))
        try:
            (winutil.data_dir() / 'last_auto_error.json').write_text(
                json.dumps({'time': time.strftime('%Y-%m-%d %H:%M:%S'),
                            'error': str(e)[:1000]}, ensure_ascii=False, indent=1),
                encoding='utf-8')
        except Exception:
            pass
        return 1


def _setup_elevated():
    out = {'time': time.strftime('%Y-%m-%d %H:%M:%S'), 'is_admin': winutil.is_admin()}
    try:
        out['cleanup'] = autotask.cleanup_legacy()
    except Exception as e:
        out['cleanup_error'] = f'{type(e).__name__}: {e}'
    try:
        autotask.register_task()
        out['register'] = 'ok'
    except Exception as e:
        out['register_error'] = f'{type(e).__name__}: {e}'
    try:
        out['task_exists'] = autotask.task_exists()
        out['legacy_left'] = [t for t in autotask.LEGACY_TASKS if autotask.task_exists(t)]
    except Exception as e:
        out['verify_error'] = str(e)
    try:
        (ROOT / 'elevated_setup_result.json').write_text(
            json.dumps(out, ensure_ascii=False, indent=1), encoding='utf-8')
    except Exception:
        pass
    log('setup_elevated: ' + json.dumps(out, ensure_ascii=False))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog='claude-zh')
    ap.add_argument('--status', action='store_true')
    ap.add_argument('--patch', action='store_true')
    ap.add_argument('--auto', action='store_true')
    ap.add_argument('--restore', action='store_true')
    ap.add_argument('--register-task', action='store_true')
    ap.add_argument('--unregister-task', action='store_true')
    ap.add_argument('--cleanup-legacy', action='store_true')
    ap.add_argument('--install', action='store_true', help='汉化 + 开启自动汉化 + 清理旧配置')
    ap.add_argument('--target', default='', help='对指定 app 目录做沙盒测试（不读 MSIX 包）')
    ap.add_argument('--no-translate', action='store_true')
    ap.add_argument('--wait-running', type=int, default=0)
    ap.add_argument('--force', action='store_true')
    ap.add_argument('--setup-elevated', action='store_true', help='内部使用：在提权进程中注册事件任务并清理旧任务/快捷方式')
    ap.add_argument('--disable-updates', action='store_true', help='一键切断 Claude 自动更新')
    ap.add_argument('--enable-updates', action='store_true', help='恢复 Claude 自动更新')
    ap.add_argument('--update-status', action='store_true', help='显示自动更新开关状态')
    args = ap.parse_args(argv)
    target = args.target or None

    if args.setup_elevated:
        return _setup_elevated()
    if args.status or not any([args.patch, args.auto, args.restore, args.register_task,
                               args.unregister_task, args.cleanup_legacy, args.install,
                               args.disable_updates, args.enable_updates, args.update_status]):
        return _print_status()
    if args.update_status:
        print(json.dumps(updater.get_status(), ensure_ascii=False, indent=2))
        return 0
    if args.disable_updates or args.enable_updates:
        st, msgs = updater.set_disabled(bool(args.disable_updates), log_cb=_print_progress)
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0

    if args.auto:
        return _auto()

    if args.setup_elevated:
        return _setup_elevated()

    try:
        if args.cleanup_legacy:
            for m in autotask.cleanup_legacy():
                print(m)
        if args.install and not autotask.task_exists():
            try:
                autotask.register_task()
                print('已注册自动汉化任务')
            except Exception as e:
                print('注册自动任务失败：', e)
        if args.register_task:
            autotask.register_task()
            print('已注册自动汉化任务')
        if args.unregister_task:
            autotask.unregister_task()
            print('已关闭自动汉化任务')
        if args.restore:
            patcher.restore_official(target_app=target, progress=_print_progress)
        if args.patch or args.install:
            res = patcher.patch(target_app=target, progress=_print_progress,
                                translate=not args.no_translate,
                                wait_running_sec=args.wait_running, force=args.force)
            print(json.dumps({'ok': res['ok'], 'already': res.get('already'),
                              'version': res.get('version')}, ensure_ascii=False))
        return 0
    except patcher.ClaudeRunningError as e:
        print(str(e), file=sys.stderr)
        return 3
    except Exception as e:
        print('ERROR:', e, file=sys.stderr)
        log('cli error: ' + traceback.format_exc())
        return 1


if __name__ == '__main__':
    sys.exit(main())