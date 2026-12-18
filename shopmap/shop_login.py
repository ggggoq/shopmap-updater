"""打开抖店（fxg）+ 巨量百应（buyin）后台登录页，窗口保持打开供人工扫码登录。

- 只做 goto，不点任何按钮、不提交任何表单
- 强制 --no-proxy-server，避免代理把国内站点劫持掉
- 检测到登录成功后自动把 storage_state 存盘，后续抓取/自动化直接复用

登录态判据（实测踩过的坑）：
  不能只看 URL —— 未登录时 fxg 首页也停在 fxg.jinritemai.com/；
  也不能用 passport_csrf_token / msToken / SLARDARecom_login —— 未登录时也会下发。
  真正可靠的是 sessionid / sessionid_ss / sid_guard / passport_auth_status。
"""
from __future__ import annotations

import asyncio
import re
from urllib.parse import urlsplit

from .settings import chromium_path, work_dir

TABS = [
    ("douyin_shop", "https://fxg.jinritemai.com/", {"fxg.jinritemai.com"}),
    # 巨量百应：开根路径会被 302 到 www.douyinec.com（营销官网页），那样 URL
    # 永远不含 buyin 域名 → 登录判据不成立，会白等到超时。直接开登录页。
    ("buyin", "https://buyin.jinritemai.com/index/login",
     {"buyin.jinritemai.com", "buyin.jinritemai.com.cn"}),
]
AUTH_COOKIE_RE = re.compile(r"^(sessionid|sessionid_ss|sid_guard|passport_auth_status)$", re.I)


def is_logged_in(url: str, hosts: set[str], cookies: list) -> bool:
    parts = urlsplit(url)
    host = parts.hostname
    if parts.scheme != "https" or host not in hosts:
        return False
    route = (parts.path + "#" + parts.fragment).lower()
    if any(marker in route for marker in ("login", "passport", "signin")):
        return False
    for c in cookies or []:
        domain = (c.get("domain") or "").lower()
        if domain != host and not (domain.startswith(".") and
                                   (host == domain[1:] or host.endswith(domain))):
            continue
        if c.get("value") and AUTH_COOKIE_RE.fullmatch(c.get("name") or ""):
            return True
    return False


async def login(keep_minutes: int = 30, log=print, *, shop_only: bool = False) -> dict:
    from patchright.async_api import async_playwright

    chrome = chromium_path()
    if not chrome:
        raise FileNotFoundError("没有浏览器运行时，请先在窗口里点【准备浏览器】下载")

    save_dir = work_dir() / "shop_cookies"
    save_dir.mkdir(parents=True, exist_ok=True)

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path=chrome, headless=False,
            args=["--disable-blink-features=AutomationControlled", "--no-proxy-server",
                  "--start-maximized"])
        ctx = None
        try:
            ctx = await browser.new_context(viewport={"width": 1500, "height": 950})
            tabs = [tab for tab in TABS if not shop_only or tab[0] == "douyin_shop"]
            first_page = None
            for name, url, _hosts in tabs:
                page = await ctx.new_page()
                if first_page is None:
                    first_page = page
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=90000)
                    log(f"{name}: 已打开登录窗口")
                except Exception as exc:  # noqa: BLE001
                    log(f"{name}: 打开失败 {type(exc).__name__}: {str(exc)[:120]}")
            if first_page and not first_page.is_closed():
                await first_page.bring_to_front()

            saved: set[str] = set()
            waited = 0
            timeout = False
            while waited < keep_minutes * 60:
                if not browser.is_connected() or not ctx.pages:
                    break
                try:
                    cookies = await ctx.cookies()
                except Exception:
                    if not browser.is_connected() or not ctx.pages:
                        break
                    raise
                # 扫码完成后可能在新标签打开后台。
                for name, _url, hosts in tabs:
                    if name in saved or not any(is_logged_in(pg.url, hosts, cookies) for pg in ctx.pages):
                        continue
                    await ctx.storage_state(path=str(save_dir / f"{name}.json"))
                    saved.add(name)
                    log(f"{name}: 已登录，登录态已保存 -> {save_dir / (name + '.json')}")
                if len(saved) == len(tabs):
                    break
                await asyncio.sleep(5)
                waited += 5
            else:
                timeout = True
        finally:
            try:
                if ctx is not None:
                    await ctx.close()
            finally:
                await browser.close()
    return {"saved": sorted(saved), "timeout": timeout, "waited_sec": waited}
