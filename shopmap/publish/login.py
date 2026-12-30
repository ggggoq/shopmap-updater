"""mpau 账号登录/校验：刷新各平台 cookie。

cookie 会过期（淘宝光合的会话令牌实测只活几天），过期后发布一定失败，
而且失败信息是 mpau 的「cookie is missing or expired」，不看日志很难定位。
所以界面上要有一键重新扫码登录的入口。

登录必须**开有头浏览器**（人工扫码），程序不代替人登录。
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from ..settings import NO_WINDOW, chromium_path, mpau_dir, mpau_prefix
from ..owned_process import ProcessCleanupError, run as run_owned


def _env() -> dict:
    env = dict(os.environ)
    env.pop("HTTPS_PROXY", None)
    env.pop("HTTP_PROXY", None)
    env.pop("ALL_PROXY", None)
    env["NO_PROXY"] = "*"
    chrome = chromium_path()
    if chrome:
        env["MPAU_CHROME_PATH"] = chrome
    return env


def runtime_status() -> tuple[bool, str]:
    """从登录使用的目录启动 CLI；只有文件存在不能证明迁移后的依赖可导入。"""
    try:
        r = run_owned(mpau_prefix() + ["--help"], cwd=mpau_dir(), env=_env(),
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=30, stop_on_error=False, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired, ProcessCleanupError) as exc:
        return False, f"mpau 无法启动：{exc}"
    if r.returncode:
        lines = (r.stderr or r.stdout).strip().splitlines()
        return False, lines[-1] if lines else f"mpau 退出码 {r.returncode}"
    return True, "已安装，可启动"


def login(platform: str, account: str = "main", timeout: int = 1800) -> dict:
    """跑 mpau <platform> login --account <account> --headed，开浏览器让人扫码。

    返回 {'ok': bool, 'out': str, 'rc': int}
    """
    prefix = mpau_prefix()
    if not Path(prefix[0]).is_file():
        return {"ok": False, "out": f"找不到 mpau：{prefix[0]}", "rc": -1}
    cmd = prefix + [platform, "login", "--account", account or "main", "--headed"]
    try:
        p = run_owned(cmd, cwd=str(mpau_dir()), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout,
                           env=_env(), creationflags=NO_WINDOW)
        out = (p.stdout or "") + (p.stderr or "")
        return {"ok": p.returncode == 0, "out": out[-3000:], "rc": p.returncode}
    except subprocess.TimeoutExpired:
        return {"ok": False, "out": f"登录超时（{timeout}s），没等到扫码完成", "rc": -1}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "out": f"{type(exc).__name__}: {exc}", "rc": -1}


def check(platform: str, account: str = "main", timeout: int = 300) -> dict:
    """跑 mpau <platform> check --account <account>，返回 {'ok','out','rc'}。

    目前只有光合（tmall）实现了 check 动作，其它平台会返回「未知命令」。
    """
    prefix = mpau_prefix()
    if not Path(prefix[0]).is_file():
        return {"ok": False, "out": f"找不到 mpau：{prefix[0]}", "rc": -1}
    cmd = prefix + [platform, "check", "--account", account or "main"]
    try:
        p = run_owned(cmd, cwd=str(mpau_dir()), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout,
                           env=_env(), creationflags=NO_WINDOW)
        out = ((p.stdout or "") + (p.stderr or "")).strip()
        return {"ok": p.returncode == 0, "out": out[-1500:], "rc": p.returncode}
    except subprocess.TimeoutExpired:
        return {"ok": False, "out": "校验超时", "rc": -1}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "out": f"{type(exc).__name__}: {exc}", "rc": -1}
