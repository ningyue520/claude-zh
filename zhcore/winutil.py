"""Windows helpers: package discovery, process checks, elevation, logging."""
import base64
import ctypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path

_BUNDLE_ROOT = Path(getattr(sys, '_MEIPASS', str(Path(__file__).resolve().parent.parent)))
# For a frozen exe, resources (tm/) live in the bundle, while writable data lives beside the exe.
APP_ROOT = Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else _BUNDLE_ROOT
TM_DIR = _BUNDLE_ROOT / 'tm'


def data_dir() -> Path:
    """Writable data dir readable by BOTH normal and elevated (scheduled-task) processes.

    Note: %LOCALAPPDATA% may be EFS-encrypted on some machines (as on the dev box), and files
    encrypted by a normal process cannot be decrypted by the Task Scheduler elevated token.
    So prefer a plain folder inside the app directory, then ProgramData, then LOCALAPPDATA.
    """
    env = os.environ.get('CLAUDE_ZH_DATA')
    if env:
        p = Path(env)
        p.mkdir(parents=True, exist_ok=True)
        return p
    for cand in (APP_ROOT / 'data', Path(os.environ.get('PROGRAMDATA', r'C:\ProgramData')) / 'ClaudeZh',
                 Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'ClaudeZh'):
        try:
            cand.mkdir(parents=True, exist_ok=True)
            t = cand / '.write_test'
            t.write_text('ok', encoding='utf-8')
            t.unlink()
            return cand
        except Exception:
            continue
    return APP_ROOT / 'data'


def log(msg: str):
    try:
        d = data_dir() / 'logs'
        d.mkdir(parents=True, exist_ok=True)
        with open(d / 'engine.log', 'a', encoding='utf-8') as f:
            f.write('[%s] %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), msg))
    except Exception:
        pass


def _hidden_startupinfo():
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return si


def run(cmd, timeout=60, capture=True):
    try:
        r = subprocess.run(cmd, capture_output=capture, text=True,
                           encoding='utf-8', errors='replace', timeout=timeout,
                           stdin=subprocess.DEVNULL, startupinfo=_hidden_startupinfo())
        return r.returncode, (r.stdout or ''), (r.stderr or '')
    except subprocess.TimeoutExpired:
        return -1, '', 'timeout'
    except Exception as e:
        return -2, '', str(e)


def sys32(name: str) -> str:
    root = os.environ.get('SystemRoot', r'C:\Windows')
    return os.path.join(root, 'System32', name)


def powershell_exe() -> str:
    root = os.environ.get('SystemRoot', r'C:\Windows')
    p = os.path.join(root, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
    return p if os.path.isfile(p) else sys32('powershell.exe')


def run_ps(script: str, timeout=60):
    # -EncodedCommand avoids all quoting problems with complex scripts
    enc = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    return run([powershell_exe(), '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                '-EncodedCommand', enc], timeout=timeout)


def _get_package_registry():
    """Fast, PowerShell-free discovery from the per-user AppModel repository registry key."""
    try:
        import winreg
    except Exception:
        return None
    key_path = r'Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages'
    try:
        root = winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path)
    except Exception:
        return None
    best = None
    try:
        i = 0
        while True:
            try:
                name = winreg.EnumKey(root, i)
            except OSError:
                break
            i += 1
            if not name.startswith('Claude_'):
                continue
            try:
                sub = winreg.OpenKey(root, name)
                root_folder = winreg.QueryValueEx(sub, 'PackageRootFolder')[0]
                winreg.CloseKey(sub)
            except Exception:
                continue
            parts = name.split('_')
            if len(parts) < 5:
                continue
            ver = parts[1]
            family = f'{parts[0]}_{parts[4]}'
            try:
                vkey = tuple(int(x) for x in ver.split('.'))
            except Exception:
                vkey = (0,)
            if not Path(root_folder, 'app', 'Claude.exe').is_file():
                continue
            if best is None or vkey > best[0]:
                best = (vkey, {'full': name, 'install': Path(root_folder), 'version': ver, 'family': family})
    finally:
        try:
            winreg.CloseKey(root)
        except Exception:
            pass
    return best[1] if best else None


def get_package():
    """Return latest Claude MSIX package info or None."""
    pkg = _get_package_registry()
    if pkg:
        return pkg
    ps = ("$p = Get-AppxPackage -Name Claude | Sort-Object Version | Select-Object -Last 1; "
          "if ($p) { [pscustomobject]@{ Full=$p.PackageFullName; Install=$p.InstallLocation; "
          "Version=[string]$p.Version; Family=$p.PackageFamilyName } | ConvertTo-Json -Compress }")
    rc, out, err = run_ps(ps, timeout=40)
    out = (out or '').strip()
    if rc != 0 or not out:
        try:
            log(f'get_package failed rc={rc} out={out[:200]!r} err={(err or "")[:300]!r}')
        except Exception:
            pass
        return None
    try:
        # take last JSON line
        line = [l for l in out.splitlines() if l.strip().startswith('{')][-1]
        d = json.loads(line)
        if not d.get('Install'):
            return None
        return {'full': d['Full'], 'install': Path(d['Install']),
                'version': d['Version'], 'family': d.get('Family') or ''}
    except Exception:
        return None


def claude_running() -> bool:
    rc, out, _ = run([sys32('tasklist.exe'), '/FI', 'IMAGENAME eq claude.exe', '/NH'], timeout=20)
    return 'claude.exe' in (out or '').lower()


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_elevated(argv=None):
    """Relaunch current program elevated (UAC prompt). Returns True if launch was issued."""
    if getattr(sys, 'frozen', False):
        exe = sys.executable
        args = ' '.join(_quote(a) for a in (argv or []))
    else:
        exe = sys.executable
        script = APP_ROOT / 'gui.py'
        args = ' '.join(_quote(a) for a in ([str(script)] + list(argv or [])))
    try:
        r = ctypes.windll.shell32.ShellExecuteW(None, 'runas', exe, args, str(APP_ROOT), 1)
        return int(r) > 32
    except Exception:
        return False


def _quote(s: str) -> str:
    s = str(s)
    return '"' + s + '"' if (' ' in s or not s) else s

EXE_SUFFIX = '.exe'


def launch_command(extra_args):
    """Command/arguments used by the scheduled task to re-enter this app (hidden, logged).

    Uses a small .ps1 wrapper (like the legacy workflow) because Task Scheduler could not
    reliably start pythonw.exe directly.
    """
    if getattr(sys, 'frozen', False):
        return sys.executable, ' '.join(_quote(a) for a in extra_args)
    py = Path(sys.executable).with_name('python.exe')
    if not py.is_file():
        py = Path(sys.executable)
    cli = APP_ROOT / 'cli.py'
    logf = data_dir() / 'logs' / 'auto_task.log'
    argstr = ' '.join(extra_args)
    script = APP_ROOT / 'auto_task.ps1'
    script.write_text(
        "$py = '%s'\n$env:PYTHONIOENCODING = 'utf-8'\n& $py '%s' %s *>> '%s'\nexit $LASTEXITCODE\n"
        % (py, cli, argstr, logf), encoding='utf-8')
    return 'powershell.exe', f'-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{script}"'
