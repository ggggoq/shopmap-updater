"""「商品对应表」读写：跨平台商品主数据的唯一权威来源。

为什么必须是这张表，而不是"按货号自动匹配"（实测结论）：
- 淘宝光合商品ID（12 位）与抖音商品ID（19 位）是两套独立体系，平台**不提供**官方映射；
- 货号**不唯一**：实测同货号 `YF96464410` 对应两个抖音商品ID，而且两个商品标题一字不差，
  只有 ID 和售价不同 —— 任何"按货号猜"的算法都不可能选对；
- 抖音搜索框也不认货号（实测填 `YF95452332` → 0 结果，商家编码≠货号）。

所以唯一可靠的做法是：**人工在表里一次性定死**，程序只负责查表，
**查不到就拒绝发布，绝不猜**。

缓存：读一次要 4 个 API 调用（几百行 / 每页 100），所以落本地缓存，TTL 5 分钟。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import dws_client as dws
from .settings import MAP_FIELD, MAP_TABLE_ID, work_dir

CACHE_PATH = work_dir() / "product_map_cache.json"
CACHE_TTL_SEC = 300
_cache: dict | None = None

# 表格「失败原因」列里出现这句话 = 该去补/改「商品对应表」了
FIX_HINT = "【请更新商品对照表】"


def _norm(kh: str) -> str:
    return "".join((kh or "").split()).upper()


def _fetch_from_table() -> dict:
    rows = dws.read_table_rows(MAP_TABLE_ID, page_size=100)
    entries: dict[str, dict] = {}
    conflicts: dict[str, list] = {}
    for row in rows:
        cells = row.get("cells") or {}
        kh = dws.cell_to_text(cells.get(MAP_FIELD["款号"])).strip()
        if not kh:
            continue
        key = _norm(kh)
        item = {
            "款号": kh,
            "光合商品ID": dws.cell_to_text(cells.get(MAP_FIELD["光合商品ID"])).strip(),
            "抖音商品ID": dws.cell_to_text(cells.get(MAP_FIELD["抖音商品ID"])).strip(),
            "商品标题": dws.cell_to_text(cells.get(MAP_FIELD["商品标题"])).strip(),
            "小黄车标题": dws.cell_to_text(cells.get(MAP_FIELD["小黄车标题"])).strip(),
            "多ID区分依据": dws.cell_to_text(cells.get(MAP_FIELD["多ID区分依据"])).strip(),
        }
        if key in entries:
            conflicts.setdefault(key, [entries[key]]).append(item)
        else:
            entries[key] = item
    for key in conflicts:
        entries.pop(key, None)
    return {"entries": entries, "conflicts": conflicts, "count": len(rows),
            "fetched_at": time.time()}


def _read_cache() -> dict | None:
    try:
        if not CACHE_PATH.is_file():
            return None
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        if time.time() - float(data.get("fetched_at", 0)) > CACHE_TTL_SEC:
            return None
        return data
    except Exception:
        return None


def load_map(refresh: bool = False) -> dict:
    global _cache
    if not refresh and _cache is not None:
        return _cache
    if not refresh:
        cached = _read_cache()
        if cached is not None:
            _cache = cached
            return cached
    data = _fetch_from_table()
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    _cache = data
    return data


def lookup(kh: str) -> dict:
    """按款号查对应表。返回 {'ok': bool, 'reason': str, 'entry': {...}}"""
    kh = (kh or "").strip()
    if not kh:
        return {"ok": False, "entry": {}, "reason": "款号为空"}
    data = load_map()
    key = _norm(kh)
    conflicts = data.get("conflicts") or {}
    if key in conflicts:
        cands = conflicts[key]
        ids = "、".join(c.get("抖音商品ID") or "?" for c in cands)
        return {"ok": False, "entry": {},
                "reason": f"商品对应表里款号 {kh} 有 {len(cands)} 条记录（抖音ID：{ids}），"
                          f"表本身有歧义，拒绝发布；请先在对应表里删到只剩一条"}
    entry = (data.get("entries") or {}).get(key)
    if not entry:
        n = len(data.get("entries") or {})
        return {"ok": False, "entry": {},
                "reason": f"款号 {kh} 不在商品对应表里（表里现有 {n} 个款号），拒绝发布；"
                          f"请先在「商品对应表」补上这个款号的淘宝ID与抖音ID"}
    return {"ok": True, "entry": entry,
            "reason": f"商品对应表命中：淘宝ID={entry.get('光合商品ID') or '-'} "
                      f"抖音ID={entry.get('抖音商品ID') or '-'}（{entry.get('多ID区分依据') or '唯一命中'}）"}


def goods_id_for(kh: str, platform: str) -> dict:
    """取某个平台要用的商品ID（只认对应表）。"""
    hit = lookup(kh)
    if not hit["ok"]:
        return hit
    entry = hit["entry"]
    if platform == "tmall":
        key, label = "光合商品ID", "光合商品ID"
    elif platform == "douyin":
        key, label = "抖音商品ID", "抖音商品ID"
    else:
        return {"ok": True, "entry": entry, "id": "", "reason": "该平台不挂商品"}
    gid = (entry.get(key) or "").strip()
    if not gid:
        return {"ok": False, "entry": entry, "id": "",
                "reason": f"商品对应表里款号 {kh} 没有{label}，拒绝发布；"
                          f"请先在「商品对应表」补上这个平台的商品ID"}
    return {"ok": True, "entry": entry, "id": gid, "reason": f"款号 {kh} → {label}={gid}"}


def stats() -> str:
    data = load_map()
    return (f"对应表款号 {len(data.get('entries') or {})} 个"
            + (f"，冲突款号 {len(data.get('conflicts') or {})} 个" if data.get("conflicts") else ""))


def read_rows_raw() -> list[dict]:
    """读对应表的原始行（带 recordId 与全部单元格）。"""
    return dws.read_table_rows(MAP_TABLE_ID, page_size=100)


def write_map_rows(rows: list[dict], *, allow_write: bool = True) -> dict:
    return dws.write_rows(rows, MAP_TABLE_ID, allow_write=allow_write)
