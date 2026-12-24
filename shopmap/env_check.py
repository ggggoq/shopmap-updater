# -*- coding: utf-8 -*-
"""统一的「发布环境」检查（首页第一步用）。

原来这套检查散在三个页签（① 对照表 / ② 素材导入 / ③ 发布执行）里，重复且口径不一。
现在收敛到这里：首页点【环境自检并确认】，确认后才允许发布。

三个设计取舍：
- cookie 文件存在 ≠ 还有效（实测过：文件在、发布报 cookie 过期），所以这里只报文件与天数，
  真正的有效性交给 check_tmall()（要开一次浏览器，约 10 秒）。
- 确认是**一次性的**：每次发布开跑就清掉，下次发布要重新点，避免"早上确认、晚上拿着过期态发"。
- 检查项分「必须」和「提示」：必须项不过就是不能发；提示项只影响体验（如 ffmpeg 缺失只影响抖音压片）。
"""
from __future__ import annotations

import time
from datetime import datetime

_CONFIRMED_AT: float = 0.0

# 必须项（缺一个就判定"环境未就绪"）
REQUIRED = ("钉钉登录", "浏览器", "dws shim", "抖店登录态", "光合登录文件", "mpau")


def _age_days(path) -> "int | None":
    try:
        return int((time.time() - path.stat().st_mtime) / 86400)
    except Exception:
        return None


def _age_text(path) -> str:
    d = _age_days(path)
    if d is None:
        return "缺失"
    try:
        t = datetime.fromtimestamp(path.stat().st_mtime).strftime("%m-%d %H:%M")
    except Exception:
        t = "-"
    return f"{d} 天前（{t}）"


def test_table_connection() -> str:
    """用实际写表所用的 dws、身份和主表测试，只读一页，不展示业务数据。"""
    from . import dws_client as dws
    from .settings import MAIN_FIELD, MAIN_TABLE_ID
    rows = dws.read_table_rows(MAIN_TABLE_ID, page_size=1, max_pages=1,
                               field_ids=[MAIN_FIELD["视频路径"]], timeout=15)
    if rows and not rows[0].get("recordId"):
        raise dws.DwsError("主表应答中缺少行号，未确认读表成功")
    return "钉钉主表当前可读" + ("（表中暂无记录）。" if not rows else "。")


def _check_douyin_shop_cookie(path) -> tuple[bool, str]:
    """轻量校验抖店登录态文件：存在 + JSON 有效 + 含账号级认证 cookie。"""
    import json
    from . import shop_login

    if not path.is_file():
        return False, "缺失（请点右上角『登录抖店（扫码）』，外部浏览器登录不生效）"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        cookies = data.get("cookies") if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return False, "文件已损坏（请点右上角『登录抖店（扫码）』，外部浏览器登录不生效）"
    if not isinstance(cookies, list) or not cookies:
        return False, "内容为空（请点右上角『登录抖店（扫码）』，外部浏览器登录不生效）"
    if not shop_login._has_cookie(cookies, "fxg.jinritemai.com", shop_login.AUTH_COOKIE_RE):
        return False, "登录态无效（请点右上角『登录抖店（扫码）』，外部浏览器登录不生效）"
    return True, _age_text(path)


def snapshot() -> dict:
    """检查一遍，返回 {"items": [(名称, 是否OK, 说明, 是否必须)], "ok": bool, "text": str}。"""
    items: list[tuple[str, bool, str, bool]] = []

    # 钉钉
    try:
        from . import dws_client as dws
        st = dws.auth_status()
        ok = bool(st.get("authenticated"))
        items.append(("钉钉登录", ok, st.get("user_name") or "-", True))
    except Exception as exc:  # noqa: BLE001
        items.append(("钉钉登录", False, str(exc)[:60], True))

    # 浏览器
    try:
        from .settings import chromium_path
        ch = chromium_path()
        items.append(("浏览器", bool(ch), "已就绪" if ch else "缺失（需下载 Chromium）", True))
    except Exception as exc:  # noqa: BLE001
        items.append(("浏览器", False, str(exc)[:60], True))

    # dws shim（附件上传 / AI 生成）
    try:
        from . import material_importer as mi
        ok, msg = mi.shim_status()
        items.append(("dws shim", ok, "可用" if ok else msg[:60], True))
    except Exception as exc:  # noqa: BLE001
        items.append(("dws shim", False, str(exc)[:60], True))

    # 抖店登录态（主图 / 挂车都靠它）
    try:
        from .settings import douyin_shop_cookie
        p = douyin_shop_cookie()
        ok, detail = _check_douyin_shop_cookie(p)
        items.append(("抖店登录态", ok, detail, True))
    except Exception as exc:  # noqa: BLE001
        items.append(("抖店登录态", False, str(exc)[:60], True))

    # 光合 cookie（文件在≠有效）
    try:
        from .settings import mpau_cookie
        p = mpau_cookie("tmall", "main")
        items.append(("光合登录文件", p.is_file(), _age_text(p), True))
    except Exception as exc:  # noqa: BLE001
        items.append(("光合登录文件", False, str(exc)[:60], True))

    # mpau
    try:
        from .publish.login import runtime_status
        ok, msg = runtime_status()
        items.append(("mpau", ok, msg, True))
    except Exception as exc:  # noqa: BLE001
        items.append(("mpau", False, str(exc)[:60], True))

    # ffmpeg（只影响抖音压片，算提示项）
    try:
        from .settings import ffmpeg_exe
        p = ffmpeg_exe()
        items.append(("ffmpeg", p.is_file(), "已安装" if p.is_file() else "缺失（抖音大文件压片会失败）", False))
    except Exception as exc:  # noqa: BLE001
        items.append(("ffmpeg", False, str(exc)[:60], False))

    ok_all = all(ok for name, ok, _, must in items if must)
    text = " · ".join(f"{n}{'✓' if ok else '✗'}" for n, ok, _, must in items if must)
    return {"items": items, "ok": ok_all, "text": text}


def bad_items(snap: dict) -> list[tuple[str, str]]:
    """没通过的必须项：[("抖店登录态", "缺失")]。"""
    return [(n, d) for n, ok, d, must in snap["items"] if must and not ok]


def mark_confirmed() -> None:
    global _CONFIRMED_AT
    _CONFIRMED_AT = time.time()


def clear_confirm() -> None:
    global _CONFIRMED_AT
    _CONFIRMED_AT = 0.0


def is_confirmed() -> bool:
    return _CONFIRMED_AT > 0


def confirmed_at_text() -> str:
    if not _CONFIRMED_AT:
        return ""
    return datetime.fromtimestamp(_CONFIRMED_AT).strftime("%H:%M")


# ---------------------------------------------------------------- 登录 / 校验
def check_tmall(account: str = "main", retries: int = 3) -> dict:
    """真实校验光合登录态。mpau check 会把网络超时也报成 invalid，所以重试几次。"""
    from .publish import login as mlogin
    last = {"ok": False, "out": "未执行"}
    for i in range(max(1, retries)):
        try:
            r = mlogin.check("tmall", account)
        except Exception as exc:  # noqa: BLE001
            r = {"ok": False, "out": f"{type(exc).__name__}: {exc}"}
        if r.get("ok"):
            r["attempts"] = i + 1
            return r
        last = r
    last["attempts"] = max(1, retries)
    return last


def login_tmall(account: str = "main", keep_minutes: int = 30, log=None) -> dict:
    """开有头浏览器让人扫码登录光合（mpau 自带 10 分钟等待）。"""
    from .publish import login as mlogin
    if log:
        log("正在打开光合登录窗口，请在弹出的浏览器里扫码（最多 30 分钟）…")
    r = mlogin.login("tmall", account, timeout=max(600, keep_minutes * 60))
    return r


def login_douyin(keep_minutes: int = 30, log=None) -> dict:
    """开有头浏览器让人扫码登录抖店。

    注意：shop_login.login 是 async 函数，**必须 asyncio.run 包一层**。
    之前直接调用只是创建协程对象就返回（RuntimeWarning: coroutine was never
    awaited），浏览器根本不会弹出来 —— 界面上就是「点了扫码登录没反应」。
    """
    import asyncio

    from .shop_login import login
    if log:
        log(f"正在打开抖店登录窗口，请扫码登录（最多 {keep_minutes} 分钟）。")
    return asyncio.run(login(keep_minutes=keep_minutes, log=log or (lambda m: None),
                             shop_only=True))


def install_browser(log=None) -> bool:
    from .settings import install_chromium
    return install_chromium(log=log or (lambda m: None))
