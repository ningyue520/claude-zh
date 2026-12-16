"""Event-triggered auto re-patch: a dormant Task Scheduler task that wakes only when the
Claude MSIX package finishes registering/updating (AppXDeploymentServer Event ID 400)."""
import base64
import os
import subprocess
import tempfile
from pathlib import Path

from . import winutil
from .winutil import log

TASK_NAME = 'ClaudeZh-AutoPatch'
LEGACY_TASKS = ('ClaudeZhRepatch-Auto', 'ClaudeZhRepatch-Now')


def _current_sid() -> str:
    rc, out, _ = winutil.run_ps("[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value")
    return (out or '').strip().splitlines()[-1].strip() if rc == 0 and (out or '').strip() else ''


def _xml_escape(s: str) -> str:
    return (s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
            .replace('"', '&quot;'))


def build_task_xml() -> str:
    sid = _current_sid()
    if not sid:
        raise RuntimeError('无法获取当前用户 SID')
    pkg_exe = winutil.APP_ROOT / 'ClaudeZh' / 'ClaudeZh.exe'
    if pkg_exe.is_file():
        cmd, args, wd = str(pkg_exe), '--auto', str(pkg_exe.parent)
    else:
        cmd, args = winutil.launch_command(['--auto'])
        wd = str(winutil.APP_ROOT)
    # XPath filter: EventID 400 (package register succeeded) whose PackageDisplayName is Claude
    # (Event Log XPath parser does not accept contains(); exact match on DisplayName is stable)
    xpath = ("*[System[(EventID=400)]] and "
             "*[EventData[Data[@Name='PackageDisplayName']='Claude']]")
    subscription = ("<QueryList><Query Id=\"0\" Path=\"Microsoft-Windows-AppXDeploymentServer/Operational\">"
                    f"<Select Path=\"Microsoft-Windows-AppXDeploymentServer/Operational\">{_xml_escape(xpath)}</Select>"
                    "</Query></QueryList>")
    return f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Claude 中文汉化：Claude Desktop 更新完成后自动重新汉化。仅在更新注册事件发生时运行，平时休眠不占资源。</Description>
    <URI>\\{TASK_NAME}</URI>
  </RegistrationInfo>
  <Triggers>
    <EventTrigger>
      <Enabled>true</Enabled>
      <Subscription>{_xml_escape(subscription)}</Subscription>
      <Delay>PT3S</Delay>
    </EventTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{sid}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{_xml_escape(cmd)}</Command>
      <Arguments>{_xml_escape(args)}</Arguments>
      <WorkingDirectory>{_xml_escape(wd)}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
'''


def register_task():
    xml = build_task_xml()
    fd, path = tempfile.mkstemp(suffix='.xml', prefix='claudezh-task-')
    try:
        os.close(fd)
        Path(path).write_bytes(xml.encode('utf-16'))
        rc, out, err = winutil.run([winutil.sys32('schtasks.exe'), '/Create', '/TN', TASK_NAME, '/XML', path, '/F'], timeout=60)
        if rc != 0:
            msg = (err or out or '').strip()
            if '拒绝访问' in msg or 'Access is denied' in msg:
                raise PermissionError('需要管理员权限才能注册自动汉化任务')
            raise RuntimeError(f'注册计划任务失败 rc={rc}: {msg[:300]}')
        log('auto task registered: ' + TASK_NAME)
        return True
    finally:
        try:
            os.unlink(path)
        except Exception:
            pass


def unregister_task(name=TASK_NAME):
    rc, out, err = winutil.run([winutil.sys32('schtasks.exe'), '/Delete', '/TN', name, '/F'], timeout=40)
    ok = rc == 0 or '找不到' in (out + err) or 'cannot find' in (out + err).lower()
    if ok:
        log('auto task removed: ' + name)
    return ok


def task_exists(name=TASK_NAME) -> bool:
    # Task file presence is readable without elevated rights and also works under restricted tokens.
    tfile = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'Tasks' / name
    try:
        if tfile.is_file():
            return True
    except Exception:
        pass
    rc, _out, _err = winutil.run([winutil.sys32('schtasks.exe'), '/Query', '/TN', name], timeout=30)
    return rc == 0


def cleanup_legacy():
    """Remove old polling tasks and restore shortcuts to the official Claude entry."""
    msgs = []
    for t in LEGACY_TASKS:
        if task_exists(t):
            unregister_task(t)
            msgs.append(f'已移除旧计划任务 {t}')
    # restore official desktop shortcut and drop the custom launcher shortcut
    pkg = winutil.get_package()
    family = (pkg or {}).get('family') or ''
    if family:
        ps = r'''
$ws = New-Object -ComObject WScript.Shell
$desk = [Environment]::GetFolderPath('Desktop')
$lnk = Join-Path $desk 'Claude.lnk'
# Only fix a shortcut that still points at the old custom launcher; never recreate one the user deleted.
if (Test-Path -LiteralPath $lnk) {
  $chk = $ws.CreateShortcut($lnk)
  if ($chk.TargetPath -like '*wscript.exe' -or $chk.TargetPath -like '*launch_claude*' -or $chk.Arguments -like '*launch_claude*') {
    $sc = $ws.CreateShortcut($lnk)
    $sc.TargetPath = Join-Path $env:WINDIR 'explorer.exe'
    $sc.Arguments = 'shell:AppsFolder\FAMILY!Claude'
    $sc.Description = 'Claude'
    $sc.Save()
    Write-Output 'RESTORED'
  }
}
$old = Join-Path ([Environment]::GetFolderPath('Programs')) 'Claude 中文版.lnk'
if (Test-Path -LiteralPath $old) { Remove-Item -LiteralPath $old -Force }
'''.replace('FAMILY', family)
        rc, out, err = winutil.run_ps(ps)
        if rc == 0:
            msgs.append('桌面快捷方式已还原为官方 Claude 入口')
        else:
            msgs.append('快捷方式还原跳过：' + (err or out).strip()[:120])
    return msgs


def status():
    return {'task_name': TASK_NAME, 'exists': task_exists(TASK_NAME)}