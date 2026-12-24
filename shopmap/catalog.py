"""抖店商品目录抓取（只读）。

为什么不能用 DOM 抓：商品表是虚拟列表（只渲染视口内约 10 行），翻页还会和渲染互相干扰，
实测只能稳定抓到一半。正解是**在页面内 fetch 复用会话与 token**，
直接调列表接口 `/product/tproduct/list`，逐页拿全（实测 393/393）。

货号没有独立字段：它藏在商品的属性里（product_format_new 等），
用「1~3 个字母 + 6~9 位数字」的形态正则从整条 item 里提取（实测 393/393 唯一命中）。

只读：只读取商品列表，不做任何写操作。
"""
from __future__ import annotations

import asyncio
import json
import re
import re as _re
from pathlib import Path
from urllib.parse import urlsplit

from . import shop_login
from .settings import chromium_path, work_dir

SHOP_STATE = work_dir() / "shop_cookies" / "douyin_shop.json"
LIST_URL = "https://fxg.jinritemai.com/ffa/g/list"
CATALOG_JSONL = work_dir() / "shop_catalog_api.jsonl"
CATALOG_CSV = work_dir() / "shop_catalog_api.csv"

HUOHAO_RE = re.compile(r"\b([A-Z]{1,3}\d{6,9})\b")

_FXG_HOST = "fxg.jinritemai.com"
_CAPTCHA_PATH_MARKERS = ("verify", "captcha", "baxia", "security", "challenge", "punish")
_CAPTCHA_TEXT_MARKERS = (
    "安全验证",
    "滑动验证",
    "拼图验证",
    "请完成验证",
    "人机验证",
    "拖动滑块",
    "验证滑块",
    "向右滑动",
)
_LOGIN_TEXT_MARKERS = ("抖店登录", "扫码登录", "账号登录", "验证码登录")

_FIELDS = {
    "product_id": ("product_id",),
    "name": ("name",),
    "price": ("discount_price", "price_lower", "price"),
    "pic": ("img", "main_pic", "pic"),
    "status": ("status", "put_status"),
    "sell_num": ("sell_num", "sales"),
    "stock_num": ("stock_num", "stock"),
}


class DouyinShopAuthError(RuntimeError):
    """抖店登录态缺失、过期、未选店或触发安全验证（需回到第 ① 步重新登录）。"""

    def __init__(self, message: str, *, reason_code: str = "expired") -> None:
        super().__init__(message)
        self.reason_code = reason_code


def _pick(item: dict, keys) -> str:
    for k in keys:
        v = item.get(k)
        if v not in (None, ""):
            return str(v)
    return ""


def _validate_storage_cookies(storage: object) -> None:
    """在启动浏览器前快速校验 douyin_shop.json 是否具备账号级 + 店铺级会话 cookie。"""
    cookies = storage.get("cookies") if isinstance(storage, dict) else None
    if not isinstance(cookies, list) or not cookies:
        raise DouyinShopAuthError(
            "抖店登录态已失效或内容为空，请先去第 ① 步重新点『登录抖店（扫码）』登录并进入店铺后台",
            reason_code="expired",
        )
    has_auth = shop_login._has_cookie(cookies, _FXG_HOST, shop_login.AUTH_COOKIE_RE)
    if not has_auth:
        raise DouyinShopAuthError(
            "抖店登录态已过期，请先去第 ① 步重新点『登录抖店（扫码）』登录并进入店铺后台",
            reason_code="expired",
        )
    has_shop = shop_login._has_cookie(cookies, _FXG_HOST, shop_login.SHOP_COOKIE_RE)
    if not has_shop:
        raise DouyinShopAuthError(
            "抖店登录态尚未绑定具体店铺（停在『请选择店铺』），请先去第 ① 步重新点『登录抖店（扫码）』，扫码后点选目标店铺进入后台",
            reason_code="unselected_shop",
        )


def _diagnose_no_list_api(url: str, title: str, body_text: str, cookies: list[dict]) -> RuntimeError:
    """未捕获到 /product/tproduct/list? 时按页面路由/文案/cookie 精准归因，避免误报页面结构变更。"""
    parsed = urlsplit(url or "")
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").strip() or "/"
    path_low = path.lower()
    combined = f"{title or ''}\n{body_text or ''}"

    if (
        any(m in path_low for m in _CAPTCHA_PATH_MARKERS)
        or any(m in combined for m in _CAPTCHA_TEXT_MARKERS)
    ):
        return DouyinShopAuthError(
            "抖店弹出安全验证，请先去第 ① 步打开抖店重新登录并手动完成验证后再更新",
            reason_code="captcha",
        )

    has_auth = shop_login._has_cookie(cookies, _FXG_HOST, shop_login.AUTH_COOKIE_RE)
    has_shop = shop_login._has_cookie(cookies, _FXG_HOST, shop_login.SHOP_COOKIE_RE)

    if (
        shop_login.is_shop_select_page(combined)
        or any(m in path_low for m in shop_login._SHOP_SELECT_ROUTE_MARKERS)
        or (has_auth and not has_shop)
    ):
        return DouyinShopAuthError(
            "抖店登录态尚未绑定具体店铺（停在『请选择店铺』），请先去第 ① 步重新点『登录抖店（扫码）』，扫码后点选目标店铺进入后台",
            reason_code="unselected_shop",
        )

    if (
        host != _FXG_HOST
        or any(m in path_low for m in shop_login._LOGIN_ROUTE_MARKERS)
        or any(m in (title or "") for m in _LOGIN_TEXT_MARKERS)
        or not has_auth
    ):
        return DouyinShopAuthError(
            "抖店登录态已过期，请先去第 ① 步重新点『登录抖店（扫码）』登录并进入店铺后台",
            reason_code="expired",
        )

    safe_path = re.sub(r"[^A-Za-z0-9/_.-]", "", path)[:80] or "/"
    return RuntimeError(
        f"已进入抖店后台（路径 {safe_path}），但暂未捕获到商品列表接口；"
        "请稍后重试一次，如持续失败请到第 ① 步重新登录抖店后再试"
    )


async def _scrape(progress=None, log=None) -> list[dict]:
    def say(msg: str) -> None:
        if log:
            log(msg)

    if not SHOP_STATE.is_file():
        raise DouyinShopAuthError(
            "还没有抖店登录态，请先去第 ① 步点『登录抖店（扫码）』扫码并选店进入后台",
            reason_code="missing",
        )

    from patchright.async_api import async_playwright

    chrome = chromium_path()
    if not chrome:
        raise FileNotFoundError("没有浏览器运行时，请先在窗口里点【准备浏览器】下载")

    try:
        storage = json.loads(SHOP_STATE.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise DouyinShopAuthError(
            "抖店登录态文件损坏，请先去第 ① 步重新点『登录抖店（扫码）』登录并进入店铺后台",
            reason_code="expired",
        ) from exc
    _validate_storage_cookies(storage)

    tmpl = {"url": None}

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path=chrome,
            headless=True,
            args=["--no-proxy-server", "--disable-blink-features=AutomationControlled"],
        )
        ctx = None

        async def on_req(req):
            u = req.url
            if tmpl["url"] is None and "/product/tproduct/list?" in u and "Traction" not in u:
                tmpl["url"] = u

        async def _wait_for_api(seconds: float) -> bool:
            steps = max(1, int(seconds / 0.5))
            for _ in range(steps):
                if tmpl["url"]:
                    return True
                await asyncio.sleep(0.5)
            return bool(tmpl["url"])

        async def _read_diag_state(page, context) -> tuple[str, str, str, list[dict]]:
            cur_url = getattr(page, "url", "") or ""
            try:
                title = await page.title()
            except Exception:
                title = ""
            try:
                body = await page.evaluate(
                    "() => (document.body && document.body.innerText ? document.body.innerText.slice(0, 2000) : '')"
                )
            except Exception:
                body = ""
            try:
                cur_cookies = await context.cookies()
            except Exception:
                cur_cookies = storage.get("cookies") or []
            return cur_url, str(title or ""), str(body or ""), cur_cookies

        try:
            ctx = await browser.new_context(storage_state=storage, viewport={"width": 1700, "height": 1050})
            page = await ctx.new_page()
            page.on("request", on_req)
            await page.goto(LIST_URL, wait_until="domcontentloaded", timeout=90000)
            if not await _wait_for_api(10.0):
                cur_url, title, body, cur_cookies = await _read_diag_state(page, ctx)
                err = _diagnose_no_list_api(cur_url, title, body, cur_cookies)
                if isinstance(err, DouyinShopAuthError):
                    raise err
                # 已在 /ffa/ 后台但首次加载偏慢：安全刷新一次再等
                say("抖店商品页加载较慢，正在刷新页面重试一次…")
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    pass
                if not await _wait_for_api(8.0):
                    cur_url, title, body, cur_cookies = await _read_diag_state(page, ctx)
                    raise _diagnose_no_list_api(cur_url, title, body, cur_cookies)
            say("已定位商品列表接口")

            all_items: list[dict] = []
            total = None
            page_no = 0
            while page_no < 80:
                from .lifecycle import checkpoint
                checkpoint()
                url = _re.sub(r"([?&])page=\d+", lambda m: f"{m.group(1)}page={page_no}",
                              tmpl["url"], flags=_re.I)
                url = _re.sub(r"([?&])pageSize=\d+", lambda m: f"{m.group(1)}pageSize=20",
                              url, flags=_re.I)
                data = await page.evaluate(
                    "async (u) => { const r = await fetch(u, {credentials:'include'}); "
                    "return await r.json(); }", url)
                items = data.get("data") or data.get("list") or []
                if total is None and data.get("total") is not None:
                    total = int(data["total"])
                if not items:
                    break
                all_items.extend(items)
                if progress:
                    progress(f"正在抓取抖店商品 {len(all_items)}/{total or '?'}")
                if total and len(all_items) >= total:
                    break
                page_no += 1
                await asyncio.sleep(0.4)
        finally:
            try:
                if ctx is not None:
                    await ctx.close()
            finally:
                await browser.close()

    recs: list[dict] = []
    multi, zero = [], []
    for it in all_items:
        pid = _pick(it, _FIELDS["product_id"])
        blob = json.dumps(it, ensure_ascii=False)
        found = {f for f in HUOHAO_RE.findall(blob) if f not in pid}
        hh = next(iter(found)) if len(found) == 1 else ""
        if len(found) > 1:
            multi.append((pid, sorted(found)))
        elif not found:
            zero.append(pid)
        recs.append({
            "product_id": pid, "outer_id": hh,
            "name": _pick(it, _FIELDS["name"]), "price": _pick(it, _FIELDS["price"]),
            "pic": _pick(it, _FIELDS["pic"]), "status": _pick(it, _FIELDS["status"]),
            "sell_num": _pick(it, _FIELDS["sell_num"]), "stock_num": _pick(it, _FIELDS["stock_num"]),
        })
    say(f"抓到商品 {len(recs)} 条；货号唯一命中 {sum(1 for r in recs if r['outer_id'])} 条"
        f"，多命中 {len(multi)} 条，零命中 {len(zero)} 条")
    return recs


def scrape_catalog(progress=None, log=None) -> list[dict]:
    recs = asyncio.run(_scrape(progress=progress, log=log))
    import csv
    CATALOG_JSONL.parent.mkdir(parents=True, exist_ok=True)
    with CATALOG_JSONL.open("w", encoding="utf-8") as fp:
        for r in recs:
            fp.write(json.dumps(r, ensure_ascii=False) + "\n")
    cols = ["product_id", "outer_id", "name", "price", "pic", "status", "sell_num", "stock_num"]
    with CATALOG_CSV.open("w", encoding="utf-8-sig", newline="") as fp:
        w = csv.DictWriter(fp, fieldnames=cols)
        w.writeheader()
        for r in recs:
            w.writerow({c: r.get(c, "") for c in cols})
    return recs
