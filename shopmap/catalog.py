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

from .settings import chromium_path, work_dir

SHOP_STATE = work_dir() / "shop_cookies" / "douyin_shop.json"
LIST_URL = "https://fxg.jinritemai.com/ffa/g/list"
CATALOG_JSONL = work_dir() / "shop_catalog_api.jsonl"
CATALOG_CSV = work_dir() / "shop_catalog_api.csv"

HUOHAO_RE = re.compile(r"\b([A-Z]{1,3}\d{6,9})\b")

_FIELDS = {
    "product_id": ("product_id",),
    "name": ("name",),
    "price": ("discount_price", "price_lower", "price"),
    "pic": ("img", "main_pic", "pic"),
    "status": ("status", "put_status"),
    "sell_num": ("sell_num", "sales"),
    "stock_num": ("stock_num", "stock"),
}


def _pick(item: dict, keys) -> str:
    for k in keys:
        v = item.get(k)
        if v not in (None, ""):
            return str(v)
    return ""


async def _scrape(progress=None, log=None) -> list[dict]:
    def say(msg: str) -> None:
        if log:
            log(msg)

    if not SHOP_STATE.is_file():
        raise FileNotFoundError(
            f"抖店登录态不存在：{SHOP_STATE}\n请在窗口里点【登录抖店（扫码）】扫码登录")

    from patchright.async_api import async_playwright

    chrome = chromium_path()
    if not chrome:
        raise FileNotFoundError("没有浏览器运行时，请先在窗口里点【准备浏览器】下载")

    storage = json.loads(SHOP_STATE.read_text(encoding="utf-8"))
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

        try:
            ctx = await browser.new_context(storage_state=storage, viewport={"width": 1700, "height": 1050})
            page = await ctx.new_page()
            page.on("request", on_req)
            await page.goto(LIST_URL, wait_until="domcontentloaded", timeout=90000)
            await asyncio.sleep(8)
            if not tmpl["url"]:
                raise RuntimeError("没抓到商品列表接口（页面结构可能变了）")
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
