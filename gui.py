#!/usr/bin/env python
"""Claude 中文汉化助手 — small GUI controller (tkinter)."""
import os
import queue
import sys
import threading
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from zhcore import autotask, patcher, updater, winutil  # noqa: E402
from zhcore.winutil import data_dir, log  # noqa: E402

TITLE = 'Claude 中文汉化助手'
BG = '#1f1f1f'
FG = '#e8e8e8'
MUTED = '#9a9a9a'
ACCENT = '#d97757'


class App:
    def __init__(self):
        import tkinter as tk
        from tkinter import scrolledtext, ttk
        self.tk = tk
        self.root = tk.Tk()
        self.root.title(TITLE)
        self.root.geometry('680x600')
        self.root.minsize(620, 520)
        self.root.configure(bg=BG)
        self.q = queue.Queue()
        self.busy = False

        style = ttk.Style()
        try:
            style.theme_use('clam')
        except Exception:
            pass
        style.configure('TFrame', background=BG)
        style.configure('TLabel', background=BG, foreground=FG, font=('Microsoft YaHei UI', 10))
        style.configure('Title.TLabel', background=BG, foreground=FG, font=('Microsoft YaHei UI', 16, 'bold'))
        style.configure('Muted.TLabel', background=BG, foreground=MUTED, font=('Microsoft YaHei UI', 9))
        style.configure('TButton', font=('Microsoft YaHei UI', 10), padding=(12, 6))
        style.configure('Accent.TButton', font=('Microsoft YaHei UI', 10, 'bold'), padding=(12, 6))

        outer = ttk.Frame(self.root, padding=18)
        outer.pack(fill='both', expand=True)

        ttk.Label(outer, text=TITLE, style='Title.TLabel').pack(anchor='w')
        ttk.Label(outer, text='点官方 Claude 图标即可使用中文版 · 更新后自动重新汉化 · 平时不驻留后台',
                  style='Muted.TLabel').pack(anchor='w', pady=(2, 14))

        card = tk.Frame(outer, bg='#2a2a2a', highlightthickness=0)
        card.pack(fill='x')
        self.v_version = tk.StringVar(value='检测中 …')
        self.v_patched = tk.StringVar(value='检测中 …')
        self.v_auto = tk.StringVar(value='检测中 …')
        self.v_update = tk.StringVar(value='检测中 …')
        self.v_last = tk.StringVar(value='—')
        self._update_disabled = False
        self._row(card, 'Claude 版本', self.v_version)
        self._row(card, '汉化状态', self.v_patched)
        self._row(card, '自动汉化', self.v_auto)
        self._row(card, 'Claude 更新', self.v_update)
        self._row(card, '上次汉化', self.v_last)

        btns = ttk.Frame(outer)
        btns.pack(fill='x', pady=(14, 4))
        self.buttons = []
        self.b_patch = self._btn(btns, '立即汉化 / 修复', self.on_patch, 'Accent.TButton')
        self.b_enable = self._btn(btns, '开启自动汉化', self.on_enable)
        self.b_disable = self._btn(btns, '关闭自动汉化', self.on_disable)
        self.b_restore = self._btn(btns, '恢复官方原版', self.on_restore)
        for b in (self.b_patch, self.b_enable, self.b_disable, self.b_restore):
            b.pack(side='left', padx=(0, 8))
        btns2 = ttk.Frame(outer)
        btns2.pack(fill='x', pady=(0, 4))
        self.b_ref = self._btn(btns2, '刷新状态', self.on_refresh)
        self.b_log = self._btn(btns2, '打开日志目录', self.on_open_logs)
        self.b_update = self._btn(btns2, '一键切断自动更新', self.on_toggle_update)
        self.b_ref.pack(side='left')
        self.b_log.pack(side='left', padx=(8, 0))
        self.b_update.pack(side='left', padx=(8, 0))

        tip = ttk.Label(outer, text='首次使用请先退出 Claude，再点“立即汉化 / 修复”。开启自动汉化后，Claude 每次更新完成时会自动重打汉化（事件触发，平时休眠）。',
                        style='Muted.TLabel', wraplength=630)
        tip.pack(anchor='w', pady=(6, 8))

        self.txt = scrolledtext.ScrolledText(outer, height=14, bg='#141414', fg='#cfcfcf',
                                             insertbackground=FG, relief='flat',
                                             font=('Consolas', 9))
        self.txt.pack(fill='both', expand=True)
        self.txt.configure(state='disabled')

        self.cleanup_legacy_once()
        self.on_refresh()
        self.root.after(100, self._drain)

    def _row(self, parent, label, var):
        tk = self.tk
        f = tk.Frame(parent, bg='#2a2a2a')
        f.pack(fill='x', padx=14, pady=6)
        tk.Label(f, text=label, bg='#2a2a2a', fg=MUTED, font=('Microsoft YaHei UI', 10), width=10,
                 anchor='w').pack(side='left')
        tk.Label(f, textvariable=var, bg='#2a2a2a', fg=FG, font=('Microsoft YaHei UI', 10),
                 anchor='w', justify='left', wraplength=520).pack(side='left', fill='x', expand=True)

    def _btn(self, parent, text, cmd, style='TButton'):
        from tkinter import ttk
        b = ttk.Button(parent, text=text, command=cmd, style='Accent.TButton' if style == 'Accent.TButton' else 'TButton')
        return b

    # ---------- logging helpers
    def append(self, msg):
        self.q.put(('log', str(msg)))

    def _drain(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == 'log':
                    self.txt.configure(state='normal')
                    self.txt.insert('end', f'[{__import__("time").strftime("%H:%M:%S")}] {payload}\n')
                    self.txt.see('end')
                    self.txt.configure(state='disabled')
                elif kind == 'refresh':
                    self._refresh_ui(payload)
                elif kind == 'done':
                    self._set_busy(False)
                    if payload:
                        self._show_error(payload)
        except queue.Empty:
            pass
        self.root.after(120, self._drain)

    def _set_busy(self, busy):
        self.busy = busy
        state = 'disabled' if busy else 'normal'
        for b in list(self.buttons) + [getattr(self, 'b_ref', None), getattr(self, 'b_log', None), getattr(self, 'b_update', None)]:
            if b is None:
                continue
            try:
                b.configure(state=state)
            except Exception:
                pass

    def _show_error(self, msg):
        from tkinter import messagebox
        messagebox.showerror(TITLE, msg, parent=self.root)

    # ---------- status
    def cleanup_legacy_once(self):
        def work():
            try:
                if winutil.is_admin():
                    for m in autotask.cleanup_legacy():
                        self.append(m)
            except Exception as e:
                self.append(f'清理旧配置跳过：{e}')
        threading.Thread(target=work, daemon=True).start()

    def on_refresh(self):
        def work():
            try:
                st = patcher.get_status()
                ts = autotask.status()
                try:
                    us = updater.get_status()
                except Exception as e:
                    us = {'disabled': False, 'error': str(e)}
                self.q.put(('refresh', {'st': st, 'task': ts['exists'], 'upd': us}))
            except Exception as e:
                self.q.put(('log', f'刷新状态失败：{e}'))
        threading.Thread(target=work, daemon=True).start()

    def _refresh_ui(self, data):
        st = data['st']
        task = data['task']
        if not st.get('installed'):
            self.v_version.set('未检测到 Claude Desktop')
            self.v_patched.set('—')
            self.v_last.set('—')
        else:
            pkg = st['package']
            self.v_version.set(f"{pkg['version']}  {'（运行中）' if st['running'] else ''}")
            if st['damaged']:
                self.v_patched.set('⚠ 官方文件异常或缺失，建议恢复原版或重装 Claude')
            elif st['patched']:
                stats = (st.get('state') or {}).get('stats') or {}
                fe = (stats.get('frontend') or {}).get('entries')
                ap = (stats.get('app') or {}).get('entries')
                extra = f'（前端 {fe} 条 / 壳层 {ap} 条）' if fe else ''
                self.v_patched.set(f'✅ 已汉化，校验通过 {extra}')
            else:
                reason = st.get('message') or ''
                self.v_patched.set('⚠ 未汉化 / 需要重新汉化' + ('' if st['running'] else '（点“立即汉化 / 修复”）'))
            self.v_last.set((st.get('state') or {}).get('patched_at') or '—')
        if task:
            self.v_auto.set('✅ 已开启（Claude 更新完成时自动汉化，平时休眠）')
        else:
            self.v_auto.set('未开启（点“开启自动汉化”）')
        upd = data.get('upd') or {}
        self._update_disabled = bool(upd.get('disabled'))
        if self._update_disabled:
            parts = []
            if upd.get('config_disabled'):
                parts.append('配置库')
            if upd.get('policy_disabled'):
                parts.append('系统策略')
            self.v_update.set('🔒 已切断（' + ('、'.join(parts) or '配置') + '禁止自动更新）')
            try:
                self.b_update.configure(text='恢复自动更新')
            except Exception:
                pass
        else:
            self.v_update.set('开启（Claude 会自动检查并安装更新）')
            try:
                self.b_update.configure(text='一键切断自动更新')
            except Exception:
                pass

    # ---------- actions
    def _run(self, label, fn):
        if self.busy:
            return
        self._set_busy(True)
        self.append(f'▶ {label}')

        def work():
            err = None
            try:
                fn()
            except patcher.ClaudeRunningError as e:
                err = str(e)
            except PermissionError as e:
                err = str(e)
            except Exception as e:
                log('gui action error: ' + traceback.format_exc())
                err = f'{type(e).__name__}: {e}'
            self.q.put(('done', err))
            self.on_refresh()
        threading.Thread(target=work, daemon=True).start()

    def on_patch(self):
        def work():
            patcher.patch(progress=self.append)
        self._run('立即汉化 / 修复', work)

    def on_enable(self):
        def work():
            patcher.patch(progress=self.append)
            autotask.register_task()
            self.append('✅ 自动汉化已开启：Claude 更新完成后会自动重新汉化')
            for m in autotask.cleanup_legacy():
                self.append(m)
        self._run('开启自动汉化', work)

    def on_disable(self):
        def work():
            autotask.unregister_task()
            self.append('已关闭自动汉化（当前已打好的汉化保留）')
        self._run('关闭自动汉化', work)

    def on_restore(self):
        from tkinter import messagebox
        if not messagebox.askyesno(TITLE, '将把 Claude 恢复为官方原版文件（并清除汉化状态）。\n确定继续吗？', parent=self.root):
            return
        def work():
            patcher.restore_official(progress=self.append)
        self._run('恢复官方原版', work)

    def on_toggle_update(self):
        target_disabled = not self._update_disabled
        label = '一键切断自动更新' if target_disabled else '恢复自动更新'

        def work():
            st, msgs = updater.set_disabled(target_disabled, log_cb=self.append)
            if st.get('disabled'):
                self.append('✅ 已切断 Claude 自动更新；请完全退出并重新打开 Claude 使设置生效')
            else:
                self.append('✅ 已恢复 Claude 自动更新；请完全退出并重新打开 Claude 使设置生效')
        self._run(label, work)

    def on_open_logs(self):
        d = data_dir() / 'logs'
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(d))
        except Exception as e:
            self.append(f'打开日志目录失败：{e}')

    def run(self):
        self.root.mainloop()


def main():
    if os.environ.get('CLAUDE_ZH_NO_ELEVATE') != '1' and not winutil.is_admin():
        if winutil.relaunch_elevated(['--elevated']):
            return 0
        # if elevation was refused, still allow viewing status read-only
    if winutil.is_admin():
        try:
            autotask.cleanup_legacy()
        except Exception:
            pass
    App().run()
    return 0


if __name__ == '__main__':
    sys.exit(main())