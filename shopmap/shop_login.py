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

from .settings import chromium_path, work_dir

TABS = [
    ("douyin_shop", "https://fxg.jinritemai.com/", {"fxg.jinritemai.com"}),
    ("buyin", "https://buyin.jinritemai.com/", {"buyin.jinritemai.com", "buyin.jinritemai.com.cn"}),
]
AUTH_COOKIE_RE = re.compile(r"^(sessionid|sessionid_ss|sid_guard|passport_auth_status)$", re.I)


def is_logged_in(url: str, hosts: set[str], cookies: list) -> bool:
    low = url.lower()
    if "login" in low or "passport" in low or "signin" in low:
        return False
    if not any(h in low for h in hosts):
        return False
    for c in cookies or []:
        dom = (c.get("domain") or "").lstrip(".")
        if "jinritemai" in dom or "douyinec" in dom:
            if AUTH_COOKIE_RE.match(c.get("name") or ""):
                return True
    return False


async def login(keep_minutes: int = 30, log=print) -> None:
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
        ctx = await browser.new_context(viewport={"width": 1500, "height": 950})
        pages = []
        for i, (name, url, hosts) in enumerate(TABS):
            page = await ctx.new_page()
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=90000)
                log(f"{name}: {page.url}")
            except Exception as exc:  # noqa: BLE001
                log(f"{name}: 打开失败 {type(exc).__name__}: {str(exc)[:120]}")
            pages.append((name, page, hosts))
            if i == 0:
                await page.bring_to_front()

        saved: set[str] = set()
        waited = 0
        while waited < keep_minutes * 60:
            for name, page, hosts in pages:
                if name in saved:
                    continue
                try:
                    cur = page.url
                    cookies = await ctx.cookies()
                except Exception:
                    continue
                if not is_logged_in(cur, hosts, cookies):
                    continue
                await ctx.storage_state(path=str(save_dir / f"{name}.json"))
                saved.add(name)
                log(f"{name}: 已登录，登录态已保存 -> {save_dir / (name + '.json')}")
            if saved and len(saved) == len(TABS):
                break
            await asyncio.sleep(5)
            waited += 5
        await ctx.close()
        await browser.close()
