"""打开抖店（fxg）+ 巨量百应（buyin）后台登录页，窗口保持打开供人工扫码登录。

- 只做 goto，不点任何按钮、不提交任何表单
- 强制 --no-proxy-server，避免代理把国内站点劫持掉
- 检测到登录成功后自动把 storage_state 存盘，后续抓取/自动化直接复用

登录态判据（实测踩过的坑）：
  1. 不能只看 URL —— 未登录时 fxg 首页也停在 fxg.jinritemai.com/；
  2. 不能用 passport_csrf_token / msToken / SLARDARecom_login —— 未登录时也会下发；
  3. 账号级认证 cookie（sessionid / sessionid_ss / sid_guard / passport_auth_status）
     对多店铺子账号来说在扫码后、「请选择店铺」之前就已下发；如果此时保存并关窗，
     得到的只是未选店半成品，抓取 /ffa/g/list 会被跳回选店页。
  4. 因此 douyin_shop 必须同时满足：
     - 进入 /ffa/ 商家工作台路由（且非 login/passport/signin/选店路由）；
     - 同时具备账号级认证 cookie 与店铺级会话 cookie（PHPSESSID / PHPSESSID_SS / csrf_session_id）；
     - 页面可见文本不含「请选择店铺」等选店提示（读取异常时保守继续等待）。
"""
from __future__ import annotations

import asyncio
import re
from urllib.parse import urlsplit

from .settings import chromium_path, work_dir

TABS = [
    # 直接进入商家后台商品页：未登录会自动跳转登录页；单店铺扫码后进入 /ffa/ 后台，
    # 多店铺子账号扫码后稳定呈现「请选择店铺」，选店进入后台后再保存登录态。
    ("douyin_shop", "https://fxg.jinritemai.com/ffa/g/list", {"fxg.jinritemai.com"}),
    # 巨量百应：开根路径会被 302 到 www.douyinec.com（营销官网页），那样 URL
    # 永远不含 buyin 域名 → 登录判据不成立，会白等到超时。直接开登录页。
    ("buyin", "https://buyin.jinritemai.com/index/login",
     {"buyin.jinritemai.com", "buyin.jinritemai.com.cn"}),
]
AUTH_COOKIE_RE = re.compile(r"^(sessionid|sessionid_ss|sid_guard|passport_auth_status)$", re.I)
# 经对比选店前样本与两份选店后真实成功样本的稳定新增差集确定：
# PHPSESSID / PHPSESSID_SS（.jinritemai.com）与 csrf_session_id（fxg.jinritemai.com）
# 在选店前均不存在，选定目标店铺进入商家后台后稳定下发。
SHOP_COOKIE_RE = re.compile(r"^(PHPSESSID|PHPSESSID_SS|csrf_session_id)$", re.I)

_DOUYIN_SHOP_HOST = "fxg.jinritemai.com"
_LOGIN_ROUTE_MARKERS = ("login", "passport", "signin")
_SHOP_SELECT_ROUTE_MARKERS = (
    "choose", "select-shop", "select_shop", "shop-select", "shop_select",
    "switch-shop", "switch_shop", "bind-shop",
)
SHOP_SELECT_TEXTS = (
    "请选择店铺",
    "选择登录店铺",
    "选择店铺",
    "选择要进入的店铺",
    "选择您要登录的店铺",
)


def _has_cookie(cookies: list, host: str, pattern: re.Pattern[str]) -> bool:
    for c in cookies or []:
        domain = (c.get("domain") or "").lower()
        if domain != host and not (domain.startswith(".") and
                                   (host == domain[1:] or host.endswith(domain))):
            continue
        if c.get("value") and pattern.fullmatch(c.get("name") or ""):
            return True
    return False


def is_shop_select_page(page_text: str | None) -> bool:
    """判断页面文本是否仍停留在抖店多店铺「请选择店铺」中间页。"""
    text = page_text or ""
    return any(marker in text for marker in SHOP_SELECT_TEXTS)


def is_logged_in(url: str, hosts: set[str], cookies: list,
                 page_text: str | None = None) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    norm_hosts = {h.lower() for h in (hosts or ())}
    if parts.scheme != "https" or host not in norm_hosts:
        return False
    route = (parts.path + "#" + parts.fragment).lower()
    if any(marker in route for marker in _LOGIN_ROUTE_MARKERS):
        return False
    if not _has_cookie(cookies, host, AUTH_COOKIE_RE):
        return False
    if host == _DOUYIN_SHOP_HOST:
        if any(marker in route for marker in _SHOP_SELECT_ROUTE_MARKERS):
            return False
        if not (parts.path or "").lower().startswith("/ffa/"):
            return False
        if not _has_cookie(cookies, host, SHOP_COOKIE_RE):
            return False
        if page_text is not None and is_shop_select_page(page_text):
            return False
    return True


def _is_waiting_shop_select(url: str, hosts: set[str], cookies: list,
                            page_text: str | None = None) -> bool:
    """账号级登录已完成，但抖店尚未完成选店进入目标店铺后台。"""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    norm_hosts = {h.lower() for h in (hosts or ())}
    if parts.scheme != "https" or host != _DOUYIN_SHOP_HOST or host not in norm_hosts:
        return False
    if not _has_cookie(cookies, host, AUTH_COOKIE_RE):
        return False
    return not is_logged_in(url, hosts, cookies, page_text=page_text)


async def _read_page_text(page) -> str | None:
    """轻量读取页面标题与前段可见文本；页面跳转过渡或关闭异常时保守返回 None。"""
    try:
        if page.is_closed():
            return None
        title = await page.title()
        body = await page.evaluate(
            "() => (document.body && document.body.innerText || '').slice(0, 2000)"
        )
        return f"{title or ''}\n{body or ''}"
    except Exception:  # noqa: BLE001
        return None


async def _check_page_state(name: str, pg, hosts: set[str],
                            cookies: list) -> tuple[bool, bool]:
    """返回 (是否已完全登录就绪, 是否已扫码登录但正在等待选店)。"""
    try:
        if pg.is_closed():
            return False, False
        url = pg.url
    except Exception:  # noqa: BLE001
        return False, False

    if name != "douyin_shop":
        return is_logged_in(url, hosts, cookies), False

    if not is_logged_in(url, hosts, cookies):
        return False, _is_waiting_shop_select(url, hosts, cookies)

    text = await _read_page_text(pg)
    if text is None:
        # 页面可能处于跳转过渡态，保守等待下一轮而非提前保存关窗
        return False, False
    if is_shop_select_page(text):
        return False, True
    return True, False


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
                    if name == "douyin_shop":
                        log(f"{name}: 已打开登录窗口（如账号下有多个店铺，扫码后请点选目标店铺进入后台，"
                            f"系统确认进入店铺后会自动保存并关闭）")
                    else:
                        log(f"{name}: 已打开登录窗口")
                except Exception as exc:  # noqa: BLE001
                    log(f"{name}: 打开失败 {type(exc).__name__}: {str(exc)[:120]}")
            if first_page and not first_page.is_closed():
                await first_page.bring_to_front()

            saved: set[str] = set()
            hinted_select: set[str] = set()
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
                    if name in saved:
                        continue
                    ready = False
                    waiting_select = False
                    for pg in list(ctx.pages):
                        pg_ready, pg_waiting = await _check_page_state(name, pg, hosts, cookies)
                        if pg_ready:
                            ready = True
                            break
                        if pg_waiting:
                            waiting_select = True
                    if ready:
                        await ctx.storage_state(path=str(save_dir / f"{name}.json"))
                        saved.add(name)
                        log(f"{name}: 已登录，登录态已保存 -> {save_dir / (name + '.json')}")
                    elif waiting_select and name not in hinted_select:
                        hinted_select.add(name)
                        log(f"{name}: 已检测到扫码登录，正在等待你点选目标店铺进入后台…")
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
