"""光合待核对队列：以钉钉里的状态为准，只查作品、写回结果，不调用上传器。"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

from .. import dws_client
from ..settings import NO_WINDOW, app_dir, log_dir
from ..process_state import ProcessState, scope_id
from . import executor as ex

PF = ex.PLATFORMS["tmall"]
MARKER = re.compile(re.escape(ex._SUBMIT_MARK) + r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) \[([0-9a-f]{16})\]")


def pending(row, now):
    if ex._cell(row, PF["workid"]):
        return False
    status, note = ex._cell(row, PF["status"]), ex._cell(row, PF["fail"])
    if status == "需人工处理":
        return note.startswith(ex._VERIFY_HINT)
    # 若提交后断网/程序退出，最初确认写入的标记仍在；留足上传和首次核验时间。
    mark = MARKER.match(note)
    return bool(status == "发布中" and mark and
                now - _started(mark) >= timedelta(hours=2))


def _started(mark):
    return datetime.strptime(mark[1], "%Y-%m-%d %H:%M").replace(tzinfo=ex.TZ8)


def recheck_row(row, rows):
    rid = row["recordId"]
    identity = ex.verification_identity(row)
    original_note = ex._cell(row, PF["fail"])
    mark = MARKER.search(original_note)
    scheduled = ex.dws._cmp_key(ex.dws.row_value(row, "定时发布"))
    title = ex.dws.row_value(row, "标题")
    account = ex.account_for(row, "tmall")
    if mark and mark[2] != identity:
        result = {"reason": "提交后账号、素材、标题或排期已更改，请核对原记录"}
    elif not scheduled and not mark:
        result = {"reason": "旧记录缺少立即发布的提交时间，无法排除同名历史作品"}
    else:
        try:
            result = ex.lookup_by_title(title, scheduled=scheduled, since=_started(mark) if mark else None,
                                        account=account)
        except Exception as exc:
            result = {"reason": f"作品管理暂不可读：{type(exc).__name__}"}

    hit = result.get("hit") if result.get("found") else None
    # 浏览器核对期间可能有人工回填、改排期或另一台电脑完成了核对。
    latest = dws_client.read_records([rid])
    current = next((r for r in latest if r.get("recordId") == rid), None)
    if (not current or not pending(current, datetime.now(ex.TZ8))
            or ex.verification_identity(current) != identity or ex._cell(current, PF["fail"]) != original_note):
        return "行已更改，本轮跳过"
    if hit:
        if any(r.get("recordId") != rid and ex._cell(r, PF["workid"]) == hit.work_id for r in rows):
            result = {"reason": f"候选作品 ID {hit.work_id} 已在其他行，未覆盖"}
        else:
            note = ex.confirmed_tmall(current, hit, True)
            row["cells"].update(current["cells"])
            return f"已确认 {hit.work_id} {note}"
    marker = mark[0] if mark else "历史待核对记录"
    reason = result.get("reason") or "暂无匹配"
    ex.write_platform(current, "tmall", "需人工处理", note=ex.pending_note(marker, reason))
    return f"待复查：{reason}"


def run_once(state=None):
    state = state or ProcessState()
    if state.paused():
        return 0
    lease = state.recheck_lease()
    if not lease.acquire():
        return 0
    try:
        if state.paused():
            return 0
        return _run_locked(state)
    finally:
        lease.release()


def _run_locked(state):
    failures = 0
    with (log_dir() / "光合自动复查.log").open("a", encoding="utf-8") as log:
        now = datetime.now(ex.TZ8)
        try:
            rows = ex.dws.read_rows()
            todo = [r for r in rows if pending(r, now)]
        except Exception as exc:
            print(f"{now:%F %R} 读取待核对队列失败：{exc}", file=log)
            return 1
        print(f"{now:%F %R} 待核对 {len(todo)} 条", file=log, flush=True)
        for row in todo:
            if state.paused():
                print("已请求完全退出；本轮停止启动下一条复查。", file=log, flush=True)
                break
            try:
                detail = recheck_row(row, rows)
            except Exception as exc:
                detail = f"本轮未完成，下轮重试：{exc}"
                failures += 1
            print(f"{row['recordId']} {detail}", file=log, flush=True)
    return int(bool(failures))


def ensure_task(*, resume=False, state=None):
    """登记为当前用户的 Windows 任务；相同安装重复启动不会重置下次执行时间。"""
    state = state or ProcessState()
    if state.paused() and not resume:
        return
    exe = str(Path(sys.executable).resolve())
    args = "--recheck-tmall"
    if not getattr(sys, "frozen", False):
        args = f'"{app_dir() / "main.py"}" {args}'
        windowed = Path(exe).with_name("pythonw.exe")
        if windowed.is_file():
            exe = str(windowed)
    name = "ShopMap-Guanghe-Recheck-" + scope_id()
    script = """
$ErrorActionPreference = 'Stop'
$name = $env:SHOPMAP_TASK_NAME
$old = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if ($old -and $old.State -ne 'Disabled' -and
    $old.Actions.Execute -eq $env:SHOPMAP_TASK_EXE -and $old.Actions.Arguments -eq $env:SHOPMAP_TASK_ARGS -and
    $old.Triggers.Repetition.Interval -eq 'PT30M') { exit 0 }
$action = New-ScheduledTaskAction -Execute $env:SHOPMAP_TASK_EXE -Argument $env:SHOPMAP_TASK_ARGS -WorkingDirectory $env:SHOPMAP_TASK_DIR
$trigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(30)) -RepetitionInterval (New-TimeSpan -Minutes 30)
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
"""
    env = dict(os.environ, SHOPMAP_TASK_NAME=name, SHOPMAP_TASK_EXE=exe, SHOPMAP_TASK_ARGS=args,
               SHOPMAP_TASK_DIR=str(app_dir()))
    proc = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                          env=env, capture_output=True, timeout=40, creationflags=NO_WINDOW)
    if proc.returncode:
        error = proc.stderr.decode("mbcs" if os.name == "nt" else "utf-8", errors="replace").strip()
        raise RuntimeError(f"无法登记光合半小时复查任务：{error[:500]}")
    if resume:
        from ..lifecycle import stopping
        if not stopping():
            state.resume()


def pause_task(state=None):
    """先设置协作标记，再禁后续调度；当前实例由 run_once 自己安全收尾。"""
    state = state or ProcessState()
    state.pause()
    script = """
$ErrorActionPreference = 'Stop'
$name = $env:SHOPMAP_TASK_NAME
# 枚举出错必须向调用方报告，不能把权限错误当成任务不存在。
$task = Get-ScheduledTask | Where-Object { $_.TaskName -eq $name -and $_.TaskPath -eq '\\' }
if ($task) {
    $task | Disable-ScheduledTask | Out-Null
    $after = Get-ScheduledTask -TaskName $name -TaskPath '\\'
    if ($after.Settings.Enabled) { throw '计划任务仍然启用' }
    # 同名任务可能仍由升级前的程序执行，不能仅靠新版本的协作锁判断。
    $service = New-Object -ComObject 'Schedule.Service'
    $service.Connect()
    $registered = $service.GetFolder('\\').GetTask($name)
    $deadline = (Get-Date).AddSeconds(25)
    while ($registered.GetInstances(0).Count -gt 0) {
        if ((Get-Date) -ge $deadline) { exit 3 }
        Start-Sleep -Milliseconds 500
    }
}
"""
    while True:
        proc = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                              env=dict(os.environ, SHOPMAP_TASK_NAME="ShopMap-Guanghe-Recheck-" + scope_id()),
                              capture_output=True, timeout=40, creationflags=NO_WINDOW)
        if proc.returncode != 3:
            break
    if proc.returncode:
        error = proc.stderr.decode("mbcs" if os.name == "nt" else "utf-8", errors="replace").strip()
        raise RuntimeError(f"无法暂停光合半小时复查任务：{error[:500]}")
