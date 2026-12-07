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
import subprocess
import sys
from datetime import datetime
from pathlib import Path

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

    # ---- 5. 超时 / 代理拦截 ----
    low = msg.lower()
    if isinstance(exc, TimeoutError) or "timed out" in low or "timeout" in low or "超时" in msg:
        return (
            f"【原因】请求超时：{msg}\n"
            "（本机代理软件常把钉钉表格/共享盘的请求拦成超时）\n\n"
            "【你要做什么】1) 暂时退出 Clash/代理软件；2) 确认能打开钉钉、能读到商品对应表；"
            "3) 重试 2~3 次（网络抖一下很常见）。\n\n"
            + _need("① 当时是不是开着代理", "② 重试 2~3 次是否都一样")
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


def body(obj, title: str = "") -> str:
    """弹窗正文：异常走三段式翻译，普通文本原样返回。"""
    if isinstance(obj, BaseException):
        return explain(obj, title)[1]
    return str(obj)