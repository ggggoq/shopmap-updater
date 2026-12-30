"""mpau 调用封装：跑一次发布命令并收集日志。

重要事实（源码 uploader/tmall_uploader/main.py:822-832 实测）：
mpau 点完「立即发布」只 sleep 3 秒就打「视频已提交发布」，不抓跳转 URL、不返回作品ID，
也不校验平台是否真的接受。所以本模块的 ok=True 只代表"命令跑完且没报错"，
**发布是否成功必须由平台侧反查决定**（光合 guanghe_lookup / platforms.lookup）。

原来这个文件里还有一份 build_args()，与 platforms.build_args() 重复且无人调用，
这里不再保留，避免两份参数构造规则各自漂移。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from ..settings import NO_WINDOW, chromium_path, mpau_dir, mpau_exe
from ..owned_process import run as run_owned

SUCCESS_MARK = "视频已提交发布"
COOKIE_MARK = "cookie 更新完毕"
FAIL_MARK = "UPLOAD_FAILED"
DRY_MARK = "Dry run 模式"

_SUBMIT_CLICK_MARKS = (
    "点击立即发布按钮",
    "点击定时发布按钮",
    "点击发布按钮",
)
# 仅认可明确位于提交前阶段的证据信号；严禁把裸 UPLOAD_FAILED / 通用裸 Timeout / 裸 net::ERR_
# 当作提交前证据（这些完全可能发生在已点击发布之后的回执等待或截断崩死阶段）。
_PRE_SUBMIT_EVIDENCE_RE = re.compile(
    r"TMALL_NETWORK_ERROR|cookie\s*校验时出错|"
    r"cookie is missing or expired|cookie文件已失效|光合登录已失效|"
    r"跳转登录页|登录页面|请重新登录|请先登录|Page\.goto:\s*Timeout|"
    r"无法连接光合页面|文件不存在|在本店商品库中搜索不到|"
    r"视频时长|分辨率|退出码\s*5|安全软件",
    re.I,
)


def has_pre_submit_failure_evidence(text: str) -> bool:
    """判断日志中是否存在明确的提交前失败证据（不含任何点击发布标记）。"""
    raw = str(text or "")
    if not raw.strip():
        return False
    if any(m in raw for m in _SUBMIT_CLICK_MARKS):
        return False
    return bool(_PRE_SUBMIT_EVIDENCE_RE.search(raw))


def run_publish(args: list[str], *, log_dir: Path, platform: str = "tmall",
                timeout: int = 1800) -> dict:
    """跑一次 mpau 并收集日志。

    注意：各平台的"成功标记"都只是 mpau 自己的日志措辞，不代表平台接受；
    发布是否成立必须由平台侧反查决定（光合 guanghe_lookup / platforms.lookup）。
    """
    from .platforms import PLATFORMS

    pf = PLATFORMS.get(platform, PLATFORMS["tmall"])
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    log_path = log_dir / f"{pf['cli']}_{stamp}.log"

    env = dict(os.environ)
    chrome = chromium_path()
    if chrome:
        env["MPAU_CHROME_PATH"] = chrome
    env.pop("HTTPS_PROXY", None)
    env.pop("HTTP_PROXY", None)
    env.pop("ALL_PROXY", None)
    env["NO_PROXY"] = "*"

    # 小红书：强制「headed + 手动发布」。
    # 2026-11-27 定案：小红书 2026-03-10《关于打击AI托管运营账号的治理公告》把
    # 「由工具自动发布笔记」列为治理对象，实测 11-25 那条被判「利用AI工具托管」后已不可见。
    # 因此小红书这一路的最后一步（点「发布」）必须由真人完成，脚本只负责填表。
    # headed 是必须的：小红书首发会弹「扫码验证身份」，headless 下没人能扫。
    if platform == "xiaohongshu":
        env["XHS_MANUAL_PUBLISH"] = "1"
        env["MPAU_HEADED"] = "1"
        timeout = max(timeout, 4200)   # 等真人点发布最多 70 分钟

    with log_path.open("w", encoding="utf-8", errors="replace") as fh:
        try:
            proc = run_owned(args, cwd=str(mpau_dir()), stdout=fh, stderr=subprocess.STDOUT,
                                  env=env, timeout=timeout, text=True,
                                  creationflags=NO_WINDOW)
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            if platform != "tmall":
                raise
            fh.write("\nUPLOAD_FAILED: 光合上传器等待超时，进程已停止，请先核对作品管理。\n")
            exit_code = -1
    text = log_path.read_text(encoding="utf-8", errors="replace")

    submitted = any(m in text for m in pf["success_marks"])
    dry = DRY_MARK in text
    # 2026-11-24 修正：不要把「上传失败/发布失败」当全局失败标记。
    # 一是各平台的失败提示会先出现在日志里再重试成功；二是我们自己的取证补丁会打印
    # 「📸 发布失败现场已保存」，导致小红书发布成功却被判失败（实测踩过）。
    # 只认 mpau 的显式错误码与超时。
    failed = (FAIL_MARK in text) or ("超时" in text and (platform != "tmall" or not (submitted or dry)))
    screenshot = _last_screenshot(text)
    if screenshot and platform == "tmall":
        source = mpau_dir() / screenshot
        screenshot = None
        if source.is_file() and re.fullmatch(r"tmall_(?:upload_failed|dry_run)_\d{8}_\d{6}\.png", source.name):
            try:
                copy = log_path.with_suffix(".png")
                shutil.copyfile(source, copy)
                screenshot = str(copy)
            except OSError:
                pass
    explicit_submit = exit_code == -1 or submitted or any(s in text for s in _SUBMIT_CLICK_MARKS)
    blocked_exit5 = exit_code == 5
    # 非 0 异常退出且非 dry-run/非退出码 5：若日志为空/截断/无任何可识别提交前阶段证据，
    # 保守置 submit_attempted=True（转待核对，绝不盲目重发）。
    submit_uncertain = bool(
        (exit_code != 0 or failed)
        and not dry
        and not blocked_exit5
        and not explicit_submit
        and not has_pre_submit_failure_evidence(text)
    )
    return {
        "exit": exit_code,
        "log": str(log_path),
        "submitted_hint": submitted,   # 仅表示 mpau 打出了它的成功措辞
        "submit_attempted": False if blocked_exit5 else (explicit_submit or submit_uncertain),
        "submit_uncertain": submit_uncertain,
        "blocked_exit5": blocked_exit5,
        "dry_run": dry,
        "failed": failed,
        "ok": exit_code == 0 and not failed,
        "screenshot": screenshot,
    }


def _last_screenshot(text: str) -> str | None:
    m = re.findall(r"截图已保存[:：][ \t]*([^\r\n]+?\.png)", text)
    return m[-1] if m else None
