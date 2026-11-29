"""抖音（抖店）商品解析：按「商品名称」搜索 + 按「商品货号」核对，返回**全部**候选。

设计原则（对应「100% 关联正确」这个要求）：
- **绝不猜**。同一个货号可能对应多个抖音商品ID（实测 YF96464410 → 2 个ID，
  且两个商品标题完全相同，只有 ID 和售价不同），所以匹配到多个候选时
  必须返回失败，交人工在表里显式指定。
- 匹配到唯一候选时才 ok=True。
- 候选标题会一并返回，供表里的「抖音-商品标题」做快照与后续复核。

为什么必须用货号：
- 淘宝光合商品ID（12位）与抖音商品ID（19位）是两套独立体系，无官方映射；
- 抖店商品搜索框不认货号（实测填 YF95452332 → 0 结果，商家编码≠货号），
  只能「用名称搜出候选 → 在候选里按货号核对」；
- 两边商品标题有差异（淘宝「防寒厚保暖外套」vs 抖店「轻薄…防风保暖外套」），
  标题不能当唯一锚点，货号才是硬键。

只读：只搜索与读取，不做任何商品编辑/上下架。
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from patchright.async_api import async_playwright

from ..settings import chromium_path, douyin_shop_cookie

SHOP_STATE = douyin_shop_cookie()
GOODS_LIST_URL = "https://fxg.jinritemai.com/ffa/g/list"

# 收集所有「货号命中」的行，每行抽出 商品ID + 商品标题
_PICK_ALL = """(cfg) => {
    const no = cfg.no;
    const leaves=[...document.querySelectorAll('*')].filter(e=>
        e.children.length===0 && (e.textContent||'').includes(no));
    const rows=[];
    for(const leaf of leaves){
        let e=leaf, txt=null;
        for(let i=0;i<14&&e;i++,e=e.parentElement){
            const t=(e.innerText||'').replace(/\\s+/g,' ').trim();
            if(t.includes(no) && /ID[:：]\\s*\\d{15,20}/.test(t) && t.length<400){ txt=t; break; }
        }
        if(!txt) continue;
        const m=/ID[:：]\\s*(\\d{15,20})/.exec(txt);
        if(!m) continue;
        const id=m[1];
        if(rows.some(r=>r.id===id)) continue;
        const title=txt.split(/ID[:：]/)[0].trim();
        const price=(txt.match(/价格\\s*[¥￥]\\s*([\\d.]+)/)||[])[1] || '';
        rows.push({id:id, title:title.slice(0,140), price:price, raw:txt.slice(0,170)});
    }
    return rows;
}"""


def _norm_title(s: str) -> str:
    return re.sub(r"[【】\[\]（）()《》·、，,。.！!？?：:；;\"'“”‘’/\\|_\-—\s]+", "", s or "")


def title_similarity(expect: str, cand: str) -> float:
    """期望标题对候选标题的字符 bigram 覆盖率（0~1）。用于人工快照复核。"""
    a, b = _norm_title(expect), _norm_title(cand)
    if not a or not b:
        return 0.0
    if a in b or b in a:
        return 1.0
    grams = {a[i:i + 2] for i in range(len(a) - 1)}
    if not grams:
        return 0.0
    hit = sum(1 for g in grams if g in b)
    return round(hit / len(grams), 3)


async def _resolve(name_keyword: str, goods_no: str) -> dict:
    if not SHOP_STATE.is_file():
        return {"ok": False, "id": "", "candidates": [], "reason": f"抖店登录态不存在：{SHOP_STATE}"}
    storage = json.loads(SHOP_STATE.read_text(encoding="utf-8"))
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path=chromium_path(),
            headless=True,
            args=["--no-proxy-server", "--disable-blink-features=AutomationControlled"],
        )
        ctx = await browser.new_context(storage_state=storage, viewport={"width": 1700, "height": 1050})
        page = await ctx.new_page()
        try:
            await page.goto(GOODS_LIST_URL, wait_until="domcontentloaded", timeout=90000)
            await asyncio.sleep(9)

            box = None
            for el in await page.locator("input").all():
                try:
                    if not await el.is_visible():
                        continue
                    ph = (await el.get_attribute("placeholder")) or ""
                    if "商品名称" in ph:
                        box = el
                        break
                except Exception:
                    continue
            if box is None:
                return {"ok": False, "id": "", "candidates": [], "reason": "没找到商品搜索框"}
            await box.fill(name_keyword)
            await asyncio.sleep(1)

            clicked = False
            for fr in page.frames:
                try:
                    loc = fr.get_by_text("查询", exact=True)
                    for i in range(min(await loc.count(), 5)):
                        el = loc.nth(i)
                        if await el.is_visible():
                            await el.click(timeout=10000)
                            clicked = True
                            break
                except Exception:
                    continue
                if clicked:
                    break
            await asyncio.sleep(8)

            rows = await page.evaluate(_PICK_ALL, {"no": goods_no})
            if not rows:
                return {"ok": False, "id": "", "candidates": [],
                        "reason": f"按「{name_keyword}」搜出的结果里没有货号 {goods_no}"}
            if len(rows) > 1:
                return {"ok": False, "id": "", "candidates": rows,
                        "reason": f"货号 {goods_no} 命中 {len(rows)} 个抖音商品，标题完全相同、只有ID不同，"
                                  f"无法自动判定；请在「抖音-商品编号」列人工指定其中一个"}
            return {"ok": True, "id": rows[0]["id"], "candidates": rows,
                    "reason": f"按货号 {goods_no} 唯一命中：{rows[0]['title'][:60]}"}
        finally:
            await ctx.close()
            await browser.close()


def resolve_by_name_and_no(name_keyword: str, goods_no: str) -> dict:
    """同步包装。返回 {'ok':bool,'id':抖音商品ID,'candidates':[...],'reason':说明}"""
    if not name_keyword.strip() or not goods_no.strip():
        return {"ok": False, "id": "", "candidates": [], "reason": "商品名称或商品货号为空"}
    try:
        return asyncio.run(_resolve(name_keyword.strip(), goods_no.strip()))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "id": "", "candidates": [],
                "reason": f"{type(exc).__name__}: {exc}"}


if __name__ == "__main__":
    import sys

    kw = sys.argv[1] if len(sys.argv) > 1 else "轻暖"
    no = sys.argv[2] if len(sys.argv) > 2 else "YF95452332"
    r = resolve_by_name_and_no(kw, no)
    for c in r.get("candidates", []):
        c["sim_vs_query"] = title_similarity(kw, c["title"])
    print(json.dumps(r, ensure_ascii=False, indent=2))
