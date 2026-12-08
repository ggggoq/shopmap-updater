"""光合作品管理只读反查：按标题找到刚发布的作品，取回作品ID / 发布时间 / 审核状态。

2026-11-23 本机实测结论（写死在这里，避免再次踩坑）：
- 搜索框 placeholder 是「请输入作品ID或关键字」；
- **回车不触发搜索，必须点「搜索」按钮**；
- 作品ID 直接渲染在列表行文本里（形如 ID:2073357217512652），长度 15~16 位不等；
- 页面「N个作品」才是可信命中数，`table tbody tr` 计数不可信（实测总数 6 却数出 20 行）。

本模块只做 goto / 读文本 / 截图，绝不点击发布、删除、下架。
"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from patchright.async_api import Error as BrowserError, async_playwright

from ..settings import chromium_path, mpau_cookie

GUANGHE_WORKS_URL = "https://creator.guanghe.taobao.com/page/workspace/tb"
WORK_ID_PATTERN = r"ID[:：]\s*(\d{12,20})"

TOTAL_RE = re.compile(r"(\d+)\s*个作品")


@dataclass
class WorkHit:
    work_id: str
    title: str
    published_at: str
    audit_status: str
    raw: str
    scheduled: bool = False


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def search_key(title: str) -> str:
    """给光合搜索框用的关键词。

    两条实测教训：
    1. 完整标题带 emoji 去搜 → 0 命中；
    2. 把标点删掉再拼接（"灰粉撞色，这身…" → "灰粉撞色这身…"）也 0 命中，
       因为光合按**连续文本**匹配，拼出来的串在标题里并不存在。
    正确做法：取按标点/emoji 切分后**最长的连续片段**，截前 12 字。
    """
    segs = [s for s in re.split(r"[^0-9A-Za-z\u4e00-\u9fff]+", title or "") if s]
    if not segs:
        return ""
    return max(segs, key=len)[:12]


def _parse_row(text: str) -> WorkHit | None:
    parts = [p.strip() for p in text.replace("\n", " | ").split("|")]
    joined = " | ".join(parts)
    m = re.search(WORK_ID_PATTERN, joined)
    if not m:
        return None
    work_id = m.group(1)
    published = ""
    scheduled = False
    # 实测：定时发布的行时间是「定时发布 2026-11-24 14:13修改」，不是纯时间戳，
    # 只匹配纯时间戳会把定时作品当成没有时间。
    for p in parts:
        mm = re.search(r"(定时发布)?\s*(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(:\d{2})?", p)
        if mm:
            scheduled = bool(mm.group(1))
            published = f"{mm.group(2)} {mm.group(3)}:{mm.group(4) or '00'}"
            break
    audit = ""
    for p in parts:
        if "审核" in p or "违规" in p:
            audit = p
            break
    title = ""
    for i, p in enumerate(parts):
        if p.startswith("ID:") or p.startswith("ID："):
            for q in reversed(parts[:i]):
                if q and not re.fullmatch(r"00:\d{2}", q) and "置顶" not in q:
                    title = q
                    break
            break
    return WorkHit(work_id=work_id, title=title, published_at=published,
                   audit_status=audit, raw=joined, scheduled=scheduled)


def lookup_by_title(title: str, *, since: datetime | None = None, headless: bool = True,
                    shot: Path | None = None, account: str = "main") -> dict:
    """同步入口（执行器是同步流程，这里包一层 asyncio.run）。"""
    return asyncio.run(_lookup_async(title, since=since, headless=headless, shot=shot, account=account))


async def _lookup_async(title: str, *, since: datetime | None = None, headless: bool = True,
                        shot: Path | None = None, account: str = "main") -> dict:
    """返回 {'found': bool, 'hit': WorkHit|None, 'total': int|None, 'reason': str}"""
    cookie = mpau_cookie("tmall", account)
    if not cookie.is_file():
        return {"found": False, "hit": None, "total": None, "reason": "缺少光合 cookie 文件，需先扫码登录"}

    storage = json.loads(cookie.read_text(encoding="utf-8"))
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path=chromium_path(),
            headless=headless,
            args=["--no-proxy-server", "--disable-blink-features=AutomationControlled"],
        )
        ctx = await browser.new_context(storage_state=storage, viewport={"width": 1440, "height": 900})
        page = await ctx.new_page()
        try:
            for attempt in range(2):
                try:
                    await page.goto(GUANGHE_WORKS_URL, wait_until="domcontentloaded", timeout=45000)
                    break
                except BrowserError as exc:
                    if not re.search(r"timed?_?out|timeout|ERR_CONNECTION|ERR_NAME_NOT_RESOLVED", str(exc), re.I):
                        raise
                    if attempt:
                        return {"found": False, "pause_account": True,
                                "reason": "两次连接光合作品管理页均未成功，请检查新电脑的网络"}
                    await asyncio.sleep(1)
            await page.wait_for_timeout(9000)

            kw = page.locator('input[placeholder*="关键字"], input[placeholder*="作品ID"]').first
            if await kw.count() == 0:
                return {"found": False, "hit": None, "total": None, "reason": "作品管理页找不到搜索框，页面可能改版"}

            await kw.click()
            await kw.fill(search_key(title))
            await page.wait_for_timeout(1500)

            btn = page.get_by_role("button", name="搜索").first
            if await btn.count() > 0:
                await btn.click()
            else:
                return {"found": False, "hit": None, "total": None, "reason": "找不到「搜索」按钮（回车不生效，已验证）"}
            await page.wait_for_timeout(8000)

            body = await page.inner_text("body")
            m = TOTAL_RE.search(body)
            total = int(m.group(1)) if m else None

            hits: list[WorkHit] = []
            rows = page.locator("table tbody tr")
            for i in range(await rows.count()):
                parsed = _parse_row(await rows.nth(i).inner_text())
                if parsed:
                    hits.append(parsed)

            if shot:
                await page.screenshot(path=str(shot), full_page=True)

            # 匹配一律用去 emoji 的 key，完整标题含 emoji 时精确等值会永远不成立（实测）
            key = search_key(title)
            exact = [h for h in hits if search_key(h.title) == key]
            pool = exact or [h for h in hits if key and key in _norm(h.title)]
            if since:
                # 只排除"明确早于本次执行开始时间"的行；取不到时间的行保留，交给上层人工判断。
                # 不做 or pool 回退，否则会把同名的历史作品静默当成本次成功。
                fresh = []
                for h in pool:
                    if not h.published_at:
                        fresh.append(h)
                        continue
                    try:
                        if _to_dt(h.published_at) >= since:
                            fresh.append(h)
                    except ValueError:
                        fresh.append(h)
                pool = fresh
            if not pool:
                return {
                    "found": False,
                    "hit": None,
                    "total": total,
                    "reason": f"搜索返回 {total} 个作品，但没有标题匹配「{title}」的行",
                }
            if len(pool) > 1:
                def _key(h: WorkHit):
                    try:
                        return _to_dt(h.published_at)
                    except (ValueError, TypeError):
                        return datetime.min.replace(tzinfo=timezone(timedelta(hours=8)))
                pool.sort(key=_key, reverse=True)  # 同名多条时取最新，避免命中历史作品
            return {"found": True, "hit": pool[0], "total": total, "reason": "ok"}
        finally:
            await ctx.close()
            await browser.close()


def _to_dt(text: str) -> datetime:
    """页面时间是北京时间墙钟，统一补 +08:00，避免与带时区的 since 比较时抛 TypeError。"""
    naive = datetime.strptime(text.replace("T", " ")[:16], "%Y-%m-%d %H:%M")
    return naive.replace(tzinfo=timezone(timedelta(hours=8)))
