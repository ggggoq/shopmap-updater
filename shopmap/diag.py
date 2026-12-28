"""把异常翻译成人话：出了什么事 + 你要做什么 + 需要你提供什么。

为什么要有这个：程序原来只把 `str(exc)` 甩到弹窗上（例如
`name 'PREVIEW_PX' is not defined`），用户既看不懂、也不知道该找谁。
这里按异常类型和关键字分类，统一给出三段式说明，长句子只写这几处，
界面只负责传异常对象进来。

约定：describe(exc) 返回可直接塞进 messagebox 的多行文本，
第一行是「原因」，中间是「你要做什么」，最后是「需要你提供」。
"""
from __future__ import annotations

import os
import platform
import re
import subprocess
import sys
import tempfile
import traceback
from datetime import datetime
from pathlib import Path
from . import __version__
from .catalog import DouyinShopAuthError
from .dws_client import DwsError, DwsNetworkError, safe_error_summary
from .settings import log_dir

# 程序自身缺陷：和用户操作无关，重开即可恢复，重复出现要报维护者
BUG_TYPES = (NameError, AttributeError, UnboundLocalError, TypeError, IndexError,
             ZeroDivisionError, ImportError, SyntaxError, IndentationError,
             RecursionError, StopIteration)


def _program() -> str:
    """当前程序文件 + 修改时间，方便维护者定位版本。"""
    try:
        p = Path(sys.executable if getattr(sys, "frozen", False) else __file__)
        ts = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        return f"{p}（{ts}）"
    except Exception:  # noqa: BLE001
        return str(sys.argv[0] or "未知")


def _need(*items: str) -> str:
    return "【需要你提供】" + "；".join(items)


def _tail(text: str, n: int = 3) -> str:
    lines = [ln for ln in str(text or "").splitlines() if ln.strip()]
    return " / ".join(lines[-n:])[:400]


def _desktop_folder() -> Path:
    # 由 Windows 返回当前用户实际看到的桌面（包括 OneDrive / 重定向桌面）。
    import ctypes
    from ctypes import wintypes
    path = ctypes.create_unicode_buffer(260)
    get_path = ctypes.WinDLL("shell32").SHGetFolderPathW
    get_path.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR)
    if get_path(None, 0x10, None, 0, path) != 0 or not path.value:
        raise OSError("Windows 未返回当前桌面路径")
    return Path(path.value)


def _archive_folder() -> Path:
    folder = log_dir() / "errors"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


_last_report_folder = None


def error_folder() -> Path:
    if _last_report_folder is not None and _last_report_folder.is_dir():
        return _last_report_folder
    try:
        return _desktop_folder()
    except (OSError, AttributeError):
        return _archive_folder()


def _has_structured_dws_error(payload) -> bool:
    if not isinstance(payload, dict):
        return False
    err = payload.get("error")
    return isinstance(err, dict) and bool(err)


def _report_message(exc):
    # 不拷贝外部命令、原始回执、登录数据或期望/实际单元格内容。
    if isinstance(exc, subprocess.SubprocessError):
        return f"子进程出错（返回码 {getattr(exc, 'returncode', '-')}，超时秒数 {getattr(exc, 'timeout', '-')}）"
    text = str(exc)
    if isinstance(exc, DwsError) and not isinstance(exc, DwsNetworkError) and (
            exc.payload is not None or text.startswith("dws 退出码")):
        return safe_error_summary(exc)
    if re.search(r"cookie|authorization|bearer|token|password|passwd|secret|api[_-]?key|"
                 r"密码|口令|令牌|set-cookie|storage.state", text, re.I):
        if isinstance(exc, DwsNetworkError) and _has_structured_dws_error(exc.payload):
            return f"错误信息包含登录或凭据字段，详情未收录｜{safe_error_summary(exc)}"
        return "错误信息包含登录或凭据字段，详情未收录"
    text = re.split(r"[，,；;]\s*(?:期望|实际)|\{", text, maxsplit=1)[0]
    text = re.sub(r"https?://\S+", "[网址已省略]", text, flags=re.I)
    clean = " ".join(text.split())[:700]
    if isinstance(exc, DwsNetworkError) and _has_structured_dws_error(exc.payload):
        return f"{clean}｜{safe_error_summary(exc)}"[:900]
    return clean


def report_hint(title, exc) -> str:
    """只在故障时写文件；同一个异常由后台和弹窗处理时共用同一份。"""
    global _last_report_folder
    try:
        previous = getattr(exc, "_shopmap_report", None)
        if previous:
            return f"错误日志：{previous}"
        now = datetime.now().astimezone()
        lines = [f"一键分发工具 v{__version__} · 错误报告", f"时间：{now.isoformat(timespec='seconds')}",
                 f"系统：{platform.system()} {platform.version()}", f"操作：{title}"]
        current = exc
        seen = set()
        while isinstance(current, BaseException) and id(current) not in seen:
            seen.add(id(current))
            lines.append(f"{type(current).__name__}：{_report_message(current)}")
            if getattr(current, "batch_diagnostic", None):
                lines.append(current.batch_diagnostic)
            if getattr(current, "request_diagnostic", None):
                lines.append(current.request_diagnostic)
            if getattr(current, "auth_diagnostic", None):
                lines.append(str(current.auth_diagnostic))
            if current.__traceback__:
                lines.append("代码位置（调用顺序）：")
                for frame, lineno in traceback.walk_tb(current.__traceback__):
                    code = frame.f_code
                    lines.append(f"  {Path(code.co_filename).name}:{lineno}  {code.co_name}")
            current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
        for directory in (_desktop_folder, _archive_folder):
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", dir=directory(),
                                                 prefix=now.strftime("一键分发工具-错误日志_%Y%m%d_%H%M%S_"),
                                                 suffix=".txt", delete=False) as stream:
                    stream.write("\n".join(lines) + "\n")
                break
            except (OSError, AttributeError):
                continue
        else:
            return "错误日志未能保存，请保留这张截图。"
        _last_report_folder = Path(stream.name).parent
        if isinstance(exc, BaseException):
            exc._shopmap_report = stream.name
        try:
            from . import runlog
            runlog.record("错误报告", f"{title} -> {stream.name} | {type(exc).__name__}: {_report_message(exc)}",
                          level="ERROR")
        except Exception:
            pass
        return f"错误日志：{stream.name}"
    except Exception:
        return "错误日志未能保存，请保留这张截图。"


def describe(exc: BaseException) -> str:
    """异常 → 三段式中文说明。"""
    msg = str(exc).strip() or exc.__class__.__name__
    name = exc.__class__.__name__

    # ---- 1. 程序自身 bug ----
    if isinstance(exc, BUG_TYPES):
        return (
            f"【原因】程序自身的问题，不是你的操作错：代码里用到了一个不存在的东西（{name}）。\n"
            f"原始错误：{msg}\n\n"
            "【你要做什么】什么都不用改，关掉程序重开通常就能继续；"
            "如果同一步骤每次都失败，说明这个版本有缺陷，需要重新打包。\n\n"
            + _need("① 你刚才点的是哪个页签、哪个按钮", "② 这张截图",
                    f"③ 程序文件：{_program()}")
        )

    # ---- 2. 表里少字段 / 少了某一行 ----
    if isinstance(exc, KeyError):
        return (
            f"【原因】在数据里找不到这一项：{msg}\n"
            "（多半是表格里删了/改了某一列的名字，或者对应表里缺这个款号）\n\n"
            "【你要做什么】1) 打开钉钉『商品对应表』，看表头是否还和以前一致；"
            "2) 确认出问题的款号在表里存在；3) 再重试。\n\n"
            + _need("① 缺的是哪个列名/款号", "② 表头截图（最近是否改过列名）")
        )

    # ---- 3. 路径不存在 ----
    if isinstance(exc, FileNotFoundError):
        path = getattr(exc, "filename", "") or ""
        return (
            f"【原因】找不到这个文件或文件夹：{path or msg}\n"
            "（网络共享盘掉线、文件夹改名、视频被移走，都会这样）\n\n"
            "【你要做什么】1) 在资源管理器里打开同一路径，确认还在；"
            "2) 确认能打开 \\\\192.168.2.19 这台机器的共享；3) 再点『扫描文件夹』。\n\n"
            + _need("① 能在资源管理器里打开的完整路径（直接复制地址栏）",
                    "② 如果路径变了，新路径是什么")
        )

    # ---- 3. 没权限 / 被占用 ----
    if isinstance(exc, PermissionError):
        return (
            f"【原因】没有权限，或者文件正被别的程序占用：{msg}\n\n"
            "【你要做什么】1) 关掉可能打开着它的软件（播放器、WPS、Excel、资源管理器预览）；"
            "2) 确认共享盘不是只读；3) 重试。\n\n"
            + _need("① 出问题的文件/文件夹路径", "② 它是不是在网络共享盘上")
        )

    # ---- 4. 网络共享/网盘连不上 ----
    if isinstance(exc, OSError) and (getattr(exc, "errno", None) in (51, 53, 64, 67, 1231)
                                     or "network" in msg.lower() or "unc" in msg.lower()):
        return (
            f"【原因】网络路径连不上：{msg}\n\n"
            "【你要做什么】1) 先确认能打开 \\\\192.168.2.19\\团队文件；"
            "2) 让 IT 确认共享在线；3) 再重试。\n\n"
            + _need("① 共享盘地址", "② 别的电脑能不能打开同一个路径")
        )

    # ---- 5. 请求未确认 ----
    low = msg.lower()
    if isinstance(exc, DwsNetworkError):
        return (
            f"【原因】{msg}\n\n"
            "【你要做什么】先到第 1 步「确认环境」点「测试钉钉读表」。"
            "如果刚才点了「写入表格」，请先按完整视频路径核对主表里的行和排期，不要重复提交。\n\n"
            + _need("报错时间", "这张截图和读表测试结果")
        )
    if isinstance(exc, TimeoutError) or "timed out" in low or "timeout" in low or "超时" in msg:
        return (
            "【原因】操作未在限定时间内完成。\n\n"
            "【你要做什么】如果刚才在写表或发布，请先核对表格或平台上的实际结果。\n\n"
            + _need("报错时间", "刚才点的按钮和这张截图")
        )

    # ---- 5.5 抖店登录态缺失 / 过期 / 未选店 / 安全验证 ----
    if isinstance(exc, DouyinShopAuthError):
        code = getattr(exc, "reason_code", "expired")
        if code == "captcha":
            action = (
                "1) 点左侧「① 确认环境」→ 点「登录抖店（扫码）」；\n"
                "2) 在弹出的浏览器窗口里手动完成抖店安全验证并进入目标店铺后台；\n"
                "3) 等系统提示抖店登录态保存成功后，回到第 ② 步重新点「开始更新」。"
            )
        elif code == "unselected_shop":
            action = (
                "1) 点左侧「① 确认环境」→ 重新点「登录抖店（扫码）」；\n"
                "2) 扫码后在「请选择店铺」页面点选要同步的目标店铺，进入抖店后台；\n"
                "3) 等系统自动保存登录态并关闭窗口后，回到第 ② 步重新点「开始更新」。"
            )
        else:
            action = (
                "1) 点左侧「① 确认环境」→ 点「登录抖店（扫码）」；\n"
                "2) 扫码登录（多店铺账号请点选目标店铺进入抖店后台）；\n"
                "3) 等系统提示保存成功后，回到第 ② 步重新点「开始更新」。"
            )
        return (
            f"【原因】{msg}\n\n"
            f"【你要做什么】{action}\n\n"
            + _need("① 扫码后是否已成功进入目标店铺后台", "② 重新登录后如仍失败，附上这张截图")
        )

    # ---- 6. 授权过期 ----
    if any(k in low for k in ("auth", "token", "unauthorized", "401", "未授权",
                              "登录", "expired", "credential")):
        return (
            f"【原因】登录状态失效，接口拒绝了请求：{msg}\n\n"
            "【你要做什么】打开 PowerShell 执行 `dws auth login`，按提示登录后再点一次。\n\n"
            + _need("① 你用哪个账号登录的", "② 登录后是否仍然失败")
        )

    # ---- 7. 接口返回不是 JSON ----
    if isinstance(exc, ValueError) and "json" in low:
        return (
            f"【原因】接口返回的不是正常数据（多半被代理或登录页截住了）：{msg}\n\n"
            "【你要做什么】退出代理软件；确认浏览器里能正常打开钉钉多维表；再重试。\n\n"
            + _need("① 当时是否开着代理", "② 截图这张对话框")
        )

    # ---- 8. 外部命令失败 ----
    if isinstance(exc, subprocess.CalledProcessError):
        return (
            f"【原因】调用外部命令失败（返回码 {exc.returncode}）：{exc.cmd}\n"
            f"最后输出：{_tail(exc.stderr or exc.stdout)}\n\n"
            "【你要做什么】把上面的最后输出发给维护者；临时可先重试一次。\n\n"
            + _need("① 这张截图", f"② 程序文件：{_program()}")
        )

    # ---- 9. 兜底 ----
    return (
        f"【原因】{name}：{msg}\n\n"
        "【你要做什么】先重试一次；持续失败请把这条信息发给维护者。\n\n"
        + _need("① 你刚才点了什么", "② 这张截图", f"③ 程序文件：{_program()}")
    )


def explain(exc: BaseException, title: str = "") -> tuple[str, str]:
    """给弹窗用：(标题, 正文)。标题留空时按异常类型取。"""
    if not title:
        title = "程序内部错误" if isinstance(exc, BUG_TYPES) else "操作失败"
    return title, describe(exc)


def log_lines(exc: BaseException) -> list[str]:
    """写进日志区的分条文本（保持和弹窗一致的措辞）。"""
    return ["❌ " + ln for ln in describe(exc).splitlines() if ln.strip()]


def _is_expected_business_error(exc: BaseException) -> bool:
    """预期业务校验提示（如排期视频不足/规格不合规的 BatchError）：仅弹窗说明，不往桌面写错误日志 txt。"""
    return any(cls.__name__ == "BatchError" for cls in type(exc).__mro__)


def body(obj, title: str = "") -> str:
    """弹窗正文：异常走三段式翻译，普通文本原样返回。"""
    if isinstance(obj, BaseException):
        text = explain(obj, title)[1]
        if _is_expected_business_error(obj):
            return text
        return text + "\n\n" + report_hint(title or "操作失败", obj)
    return str(obj)
