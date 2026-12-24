"""打开抖店（fxg）+ 巨量百应（buyin）后台登录页，窗口保持打开供人工扫码登录。

- 只做 goto，不点任何按钮、不提交任何表单
- 强制 --no-proxy-server，避免代理把国内站点劫持掉
- 检测到登录成功后自动把 storage_state 原子存盘，后续抓取/自动化直接复用

登录态判据（实测踩过的坑）：
  1. 不能只看 URL —— 未登录时 fxg 首页也停在 fxg.jinritemai.com/；
  2. 不能用 PHPSESSID / PHPSESSID_SS / csrf_session_id —— 实测全新未登录访问
     /ffa/g/list 跳 /login/common 时服务端就已全部下发，且删除它们仍可正常抓商品；
  3. 账号级认证 cookie（sessionid / sessionid_ss / sid_guard / passport_auth_status）
     对多店铺子账号来说在扫码后、「请选择店铺」之前就已下发，且 /ffa/g/list 是纯前端 SPA，
     刚跳转时 domcontentloaded 阶段 innerText 为空（"\\n"），若只靠文案判别会提前误保存半成品；
  4. 因此 douyin_shop 必须同时满足四重条件：
     - 进入 /ffa/ 商家工作台路由（且非 login/passport/signin/选店路由）；
     - 具备账号级认证 cookie（AUTH_COOKIE_RE）；
     - 页面已渲染非空可见文本且不含「请选择店铺」等选店提示；
     - 页内只读业务探针 fetch('/product/tproduct/list?page=0&pageSize=1') 返回
       HTTP 200、code == 0 且 data/list 为列表（服务端确认已绑定具体店铺）。
"""
from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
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
# [已废弃] 2026-12-24 真机实验证实：PHPSESSID/PHPSESSID_SS/csrf_session_id 在未登录时即已下发，
# 且缺失时仍可正常抓商品列表，不再用于任何选店/登录判据（仅保留常量名防止外部导入报错）。
SHOP_COOKIE_RE = re.compile(r"^(PHPSESSID|PHPSESSID_SS|csrf_session_id)$", re.I)

POLL_INTERVAL_SEC = 2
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
_PROBE_LIST_JS = """async (timeoutMs) => {
    const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const timer = ctrl ? setTimeout(() => ctrl.abort(), timeoutMs) : null;
    try {
        const resp = await fetch('/product/tproduct/list?page=0&pageSize=1', {
            credentials: 'include',
            signal: ctrl ? ctrl.signal : undefined,
        });
        let data = null;
        try {
            data = await resp.json();
        } catch (_) {
            data = null;
        }
        const hasList = !!(data && (Array.isArray(data.data) || Array.isArray(data.list)));
        const code = data && data.code !== undefined ? data.code : null;
        const st = data && data.st !== undefined ? data.st : null;
        const ok = resp.status === 200 && (code === 0 || code === '0') && hasList;
        return {ok, status: resp.status, code, st, has_list: hasList, error: ''};
    } catch (e) {
        return {ok: false, status: null, code: null, st: null, has_list: false, error: String(e && e.name || 'fetch_error')};
    } finally {
        if (timer !== null) clearTimeout(timer);
    }
}"""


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
        if page_text is not None:
            # SPA 刚跳转白屏返回 "\n" 时绝不能判定就绪
            if not page_text.strip() or is_shop_select_page(page_text):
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


async def _probe_douyin_shop_ready(page, timeout_ms: int = 6000) -> dict:
    """在当前抖店页执行只读业务探针，由服务端权威确认已登录且已绑定具体店铺。

    仅返回脱敏结构（status/code/st/has_list/ok/error），绝不返回商品或凭据内容。
    """
    default = {"ok": False, "status": None, "code": None, "st": None, "has_list": False, "error": "unavailable"}
    try:
        if page.is_closed():
            return {**default, "error": "page_closed"}
        res = await page.evaluate(_PROBE_LIST_JS, int(timeout_ms))
        if not isinstance(res, dict):
            return {**default, "error": "bad_probe_result"}
        status = res.get("status")
        code = res.get("code")
        st = res.get("st")
        has_list = bool(res.get("has_list"))
        ok = bool(status == 200 and code in (0, "0") and has_list)
        return {
            "ok": ok,
            "status": status,
            "code": code,
            "st": st,
            "has_list": has_list,
            "error": str(res.get("error") or "")[:48],
        }
    except Exception as exc:  # noqa: BLE001
        return {**default, "error": type(exc).__name__}


probe_douyin_shop_ready = _probe_douyin_shop_ready


async def _save_storage_state_atomic(ctx, target_path: Path) -> None:
    """先写同目录临时文件再 os.replace 原子替换，避免中断留下半截 JSON。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.parent / f".{target_path.stem}.{os.getpid()}.tmp"
    try:
        await ctx.storage_state(path=str(tmp_path))
        os.replace(str(tmp_path), str(target_path))
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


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
    if text is None or not text.strip():
        # SPA 刚跳转白屏或过渡态，保守等待下一轮而非提前保存关窗
        return False, False
    if is_shop_select_page(text):
        return False, True

    probe = await _probe_douyin_shop_ready(pg)
    if probe.get("ok") is True:
        return True, False
    return False, True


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
                            f"系统确认绑定店铺后会自动保存并关闭）")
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
                        target_path = save_dir / f"{name}.json"
                        await _save_storage_state_atomic(ctx, target_path)
                        saved.add(name)
                        if name == "douyin_shop":
                            log(f"{name}: 已确认绑定具体店铺，登录态已保存 -> {target_path}")
                        else:
                            log(f"{name}: 已登录，登录态已保存 -> {target_path}")
                    elif waiting_select and name not in hinted_select:
                        hinted_select.add(name)
                        log(f"{name}: 已检测到扫码登录，正在等待你点选目标店铺进入后台…")
                if len(saved) == len(tabs):
                    break
                await asyncio.sleep(POLL_INTERVAL_SEC)
                waited += POLL_INTERVAL_SEC
            else:
                timeout = True
        finally:
            try:
                if ctx is not None:
                    await ctx.close()
            finally:
                await browser.close()
    return {"saved": sorted(saved), "timeout": timeout, "waited_sec": waited}
