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
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from . import shop_login
from .settings import chromium_path, douyin_shop_cookie, work_dir

_DEFAULT_SHOP_STATE = douyin_shop_cookie()
SHOP_STATE = _DEFAULT_SHOP_STATE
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


def _safe_token(val: object, limit: int = 64) -> str:
    s = re.sub(r"[^A-Za-z0-9_.:/+ -]", "", str(val or "")).strip()
    return s[:limit]


def _format_auth_diagnostic(info: dict | None) -> str:
    """将脱敏诊断元数据格式化为单行文本（严格零 cookie 值、零商品/业务内容）。"""
    if not isinstance(info, dict) or not info:
        return ""
    fields = (
        ("stage", "阶段"),
        ("cookie_mtime", "登录文件时间"),
        ("cookie_count", "cookie数"),
        ("has_auth_cookie", "含账号cookie"),
        ("final_host", "落点主机"),
        ("final_path", "落点路径"),
        ("probe_status", "探针HTTP"),
        ("probe_code", "探针code"),
        ("probe_st", "探针st"),
        ("matched_rule", "归因规则"),
    )
    parts: list[str] = []
    for key, label in fields:
        if key not in info or info[key] in (None, ""):
            continue
        val = info[key]
        if isinstance(val, bool):
            txt = "true" if val else "false"
        else:
            txt = _safe_token(val, limit=80)
        if txt:
            parts.append(f"{label}={txt}")
    return ("抖店诊断：" + "；".join(parts)) if parts else ""


class DouyinShopAuthError(RuntimeError):
    """抖店登录态缺失、过期、未选店或触发安全验证（需回到第 ① 步重新登录）。"""

    def __init__(
        self,
        message: str,
        *,
        reason_code: str = "expired",
        diagnostic: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.diagnostic_info = dict(diagnostic) if isinstance(diagnostic, dict) else {}
        self.auth_diagnostic = _format_auth_diagnostic(self.diagnostic_info)


def _pick(item: dict, keys) -> str:
    for k in keys:
        v = item.get(k)
        if v not in (None, ""):
            return str(v)
    return ""


def _resolve_shop_state_path() -> Path:
    """保持与 settings.douyin_shop_cookie() 同步，同时兼容测试 monkeypatch catalog.SHOP_STATE。"""
    if SHOP_STATE != _DEFAULT_SHOP_STATE:
        return Path(SHOP_STATE)
    return douyin_shop_cookie()


def _cookie_file_meta(path: Path, cookies: list | None = None) -> dict:
    mtime = ""
    try:
        if path.is_file():
            mtime = datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds")
    except OSError:
        mtime = ""
    meta: dict[str, object] = {"cookie_mtime": mtime}
    if isinstance(cookies, list):
        meta["cookie_count"] = len(cookies)
        meta["has_auth_cookie"] = shop_login._has_cookie(cookies, _FXG_HOST, shop_login.AUTH_COOKIE_RE)
    return meta


def _is_valid_list_payload(data: object) -> bool:
    """判断 /product/tproduct/list? 响应是否为有效已登录业务列表（空列表 [] 也合法）。"""
    if not isinstance(data, dict):
        return False
    code = data.get("code")
    if code not in (0, "0"):
        return False
    return isinstance(data.get("data"), list) or isinstance(data.get("list"), list)


def _probe_from_response(status: int | None, data: object) -> dict:
    if isinstance(data, dict):
        code = data.get("code")
        st = data.get("st")
        has_list = isinstance(data.get("data"), list) or isinstance(data.get("list"), list)
        ok = bool(status == 200 and code in (0, "0") and has_list)
        return {"ok": ok, "status": status, "code": code, "st": st, "has_list": has_list}
    return {"ok": False, "status": status, "code": None, "st": None, "has_list": False}


def _validate_storage_cookies(storage: object, *, cookie_meta: dict | None = None) -> None:
    """开浏览器前仅检查 storage_state 结构非空，不再按 cookie 名称预先判死刑（避免误杀合法登录态）。"""
    cookies = storage.get("cookies") if isinstance(storage, dict) else None
    if not isinstance(cookies, list) or not cookies:
        diag_info = {
            "stage": "storage_empty",
            **(cookie_meta or {}),
            "cookie_count": 0,
            "has_auth_cookie": False,
            "matched_rule": "empty_cookies",
        }
        raise DouyinShopAuthError(
            "抖店登录态已失效或内容为空，请先去第 ① 步重新点『登录抖店（扫码）』登录并进入店铺后台",
            reason_code="expired",
            diagnostic=diag_info,
        )


def _diagnose_no_list_api(
    url: str,
    title: str,
    body_text: str,
    cookies: list[dict],
    *,
    probe: dict | None = None,
    stage: str = "list_api_probe",
    cookie_meta: dict | None = None,
) -> RuntimeError:
    """未捕获到有效 /product/tproduct/list? 时按真实页面落点、文案与服务端探针精准归因。"""
    parsed = urlsplit(url or "")
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").strip() or "/"
    path_low = path.lower()
    safe_host = re.sub(r"[^A-Za-z0-9.-]", "", host)[:80]
    safe_path = re.sub(r"[^A-Za-z0-9/_.-]", "", path)[:80] or "/"
    combined = f"{title or ''}\n{body_text or ''}"

    has_auth = shop_login._has_cookie(cookies, _FXG_HOST, shop_login.AUTH_COOKIE_RE)
    probe_dict = probe if isinstance(probe, dict) else {}
    probe_status = probe_dict.get("status")
    probe_code = probe_dict.get("code")
    probe_st = probe_dict.get("st")

    base_diag: dict[str, object] = {
        "stage": stage,
        **(cookie_meta or {}),
        "cookie_count": len(cookies or []),
        "has_auth_cookie": has_auth,
        "final_host": safe_host,
        "final_path": safe_path,
        "probe_status": probe_status,
        "probe_code": probe_code,
        "probe_st": probe_st,
    }

    if (
        any(m in path_low for m in _CAPTCHA_PATH_MARKERS)
        or any(m in combined for m in _CAPTCHA_TEXT_MARKERS)
    ):
        return DouyinShopAuthError(
            "抖店弹出安全验证，请先去第 ① 步打开抖店重新登录并手动完成验证后再更新",
            reason_code="captcha",
            diagnostic={**base_diag, "matched_rule": "captcha_page"},
        )

    if (
        shop_login.is_shop_select_page(combined)
        or any(m in path_low for m in shop_login._SHOP_SELECT_ROUTE_MARKERS)
    ):
        return DouyinShopAuthError(
            "抖店登录态尚未绑定具体店铺（停在『请选择店铺』），请先去第 ① 步重新点『登录抖店（扫码）』，扫码后点选目标店铺进入后台",
            reason_code="unselected_shop",
            diagnostic={**base_diag, "matched_rule": "shop_select_page"},
        )

    if (
        host != _FXG_HOST
        or any(m in path_low for m in shop_login._LOGIN_ROUTE_MARKERS)
        or any(m in (title or "") for m in _LOGIN_TEXT_MARKERS)
        or not has_auth
        or probe_code in (10008, "10008")
        or probe_st in (10000, "10000")
    ):
        rule = "probe_auth_expired" if probe_code in (10008, "10008") or probe_st in (10000, "10000") else "login_page_or_no_auth"
        return DouyinShopAuthError(
            "抖店登录态已过期，请先去第 ① 步重新点『登录抖店（扫码）』登录并进入店铺后台",
            reason_code="expired",
            diagnostic={**base_diag, "matched_rule": rule},
        )

    extra = ""
    if probe_status is not None or probe_code is not None:
        extra = f"（探针 HTTP={probe_status}，code={probe_code}）"
    err = RuntimeError(
        f"已进入抖店后台（路径 {safe_path}）{extra}，但暂未捕获到商品列表接口；"
        "请稍后重试一次，如持续失败请到第 ① 步重新登录抖店后再试"
    )
    err.auth_diagnostic = _format_auth_diagnostic({**base_diag, "matched_rule": "backend_no_list_api"})  # type: ignore[attr-defined]
    return err


async def _scrape(progress=None, log=None) -> list[dict]:
    def say(msg: str) -> None:
        if log:
            log(msg)

    shop_state_path = _resolve_shop_state_path()
    if not shop_state_path.is_file():
        raise DouyinShopAuthError(
            "还没有抖店登录态，请先去第 ① 步点『登录抖店（扫码）』扫码并选店进入后台",
            reason_code="missing",
            diagnostic={"stage": "file_missing", "matched_rule": "missing_cookie_file"},
        )

    from patchright.async_api import async_playwright

    chrome = chromium_path()
    if not chrome:
        raise FileNotFoundError("没有浏览器运行时，请先在窗口里点【准备浏览器】下载")

    file_meta = _cookie_file_meta(shop_state_path)
    try:
        storage = json.loads(shop_state_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise DouyinShopAuthError(
            "抖店登录态文件损坏，请先去第 ① 步重新点『登录抖店（扫码）』登录并进入店铺后台",
            reason_code="expired",
            diagnostic={"stage": "storage_corrupt", **file_meta, "matched_rule": "invalid_json"},
        ) from exc
    _validate_storage_cookies(storage, cookie_meta=file_meta)

    tmpl: dict[str, object] = {"url": None, "last_probe": None}

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path=chrome,
            headless=True,
            args=["--no-proxy-server", "--disable-blink-features=AutomationControlled"],
        )
        ctx = None

        async def on_resp(resp):
            u = resp.url
            if "/product/tproduct/list?" not in u or "Traction" in u:
                return
            try:
                status = resp.status
                data = await resp.json()
            except Exception:  # noqa: BLE001
                tmpl["last_probe"] = {"ok": False, "status": getattr(resp, "status", None), "code": None, "st": None, "has_list": False}
                return
            probe = _probe_from_response(status, data)
            tmpl["last_probe"] = probe
            if tmpl["url"] is None and probe["ok"]:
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
            page.on("response", on_resp)
            await page.goto(LIST_URL, wait_until="domcontentloaded", timeout=90000)
            if not await _wait_for_api(15.0):
                cur_url, title, body, cur_cookies = await _read_diag_state(page, ctx)
                probe = tmpl["last_probe"] or await shop_login._probe_douyin_shop_ready(page)
                err = _diagnose_no_list_api(
                    cur_url, title, body, cur_cookies,
                    probe=probe if isinstance(probe, dict) else None,
                    stage="list_api_probe",
                    cookie_meta=file_meta,
                )
                if isinstance(err, DouyinShopAuthError):
                    raise err
                # 已在 /ffa/ 后台但首次加载偏慢：安全刷新一次再等
                say("抖店商品页加载较慢，正在刷新页面重试一次…")
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    pass
                if not await _wait_for_api(10.0):
                    cur_url, title, body, cur_cookies = await _read_diag_state(page, ctx)
                    probe2 = tmpl["last_probe"] or await shop_login._probe_douyin_shop_ready(page)
                    raise _diagnose_no_list_api(
                        cur_url, title, body, cur_cookies,
                        probe=probe2 if isinstance(probe2, dict) else None,
                        stage="list_api_probe_reload",
                        cookie_meta=file_meta,
                    )
            say("已定位商品列表接口")

            all_items: list[dict] = []
            total = None
            page_no = 0
            while page_no < 80:
                from .lifecycle import checkpoint
                checkpoint()
                url = _re.sub(r"([?&])page=\d+", lambda m: f"{m.group(1)}page={page_no}",
                              str(tmpl["url"]), flags=_re.I)
                url = _re.sub(r"([?&])pageSize=\d+", lambda m: f"{m.group(1)}pageSize=20",
                              url, flags=_re.I)
                data = await page.evaluate(
                    "async (u) => { const r = await fetch(u, {credentials:'include'}); "
                    "return await r.json(); }", url)
                if isinstance(data, dict) and data.get("code") not in (0, "0", None):
                    cur_url, _title, _body, cur_cookies = await _read_diag_state(page, ctx)
                    parsed = urlsplit(cur_url or LIST_URL)
                    raise DouyinShopAuthError(
                        "抖店登录态在抓取过程中已失效，请先去第 ① 步重新点『登录抖店（扫码）』登录并进入店铺后台",
                        reason_code="expired",
                        diagnostic={
                            "stage": "pagination",
                            **file_meta,
                            "cookie_count": len(cur_cookies),
                            "has_auth_cookie": shop_login._has_cookie(cur_cookies, _FXG_HOST, shop_login.AUTH_COOKIE_RE),
                            "final_host": (parsed.hostname or "").lower(),
                            "final_path": (parsed.path or "/")[:80],
                            "probe_status": 200,
                            "probe_code": data.get("code"),
                            "probe_st": data.get("st"),
                            "matched_rule": "pagination_nonzero_code",
                        },
                    )
                items = (data.get("data") or data.get("list") or []) if isinstance(data, dict) else []
                if total is None and isinstance(data, dict) and data.get("total") is not None:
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
