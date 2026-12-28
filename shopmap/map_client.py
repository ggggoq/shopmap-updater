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

# 读「商品对应表」只需业务实际用到的 6 列，省去多余大列传输载荷（写表仍写全列）。
MAP_READ_FIELDS = [
    MAP_FIELD[k]
    for k in ("款号", "光合商品ID", "抖音商品ID", "商品标题", "小黄车标题", "多ID区分依据")
]

# 表格「失败原因」列里出现这句话 = 该去补/改「商品对应表」了
FIX_HINT = "【请更新商品对照表】"


def _norm(kh: str) -> str:
    return "".join((kh or "").split()).upper()


_sales_cache: dict[str, int] | None = None


def invalidate_sales_cache() -> None:
    """清空进程内抖店销量缓存（刷新抖店目录后调用）。"""
    global _sales_cache
    _sales_cache = None


def invalidate_cache(*, sales: bool = False) -> None:
    """清空商品对应表的内存缓存与本地磁盘缓存。"""
    global _cache
    _cache = None
    if sales:
        invalidate_sales_cache()
    try:
        CACHE_PATH.unlink(missing_ok=True)
    except OSError:
        pass


def _is_fresh(data: dict | None) -> bool:
    if not isinstance(data, dict):
        return False
    try:
        return (time.time() - float(data.get("fetched_at", 0))) <= CACHE_TTL_SEC
    except (TypeError, ValueError):
        return False


def _within_age(data: dict | None, max_age_sec: float) -> bool:
    if not isinstance(data, dict) or max_age_sec <= 0:
        return False
    try:
        fetched = float(data.get("fetched_at", 0))
        if fetched <= 0:
            return False
        age = time.time() - fetched
        return -5.0 <= age <= max_age_sec
    except (TypeError, ValueError):
        return False


def sales_index(refresh: bool = False) -> dict[str, int]:
    """抖店目录里的「总销量」：{商品ID: sell_num}。

    数据来自 ① 页『刷新抖店目录』抓下来的 data/shop_catalog_api.csv。
    同一款号挂在多个商品上时，用它挑销量最高的那个（光合ID取同一行的）。
    """
    global _sales_cache
    if _sales_cache is not None and not refresh:
        return _sales_cache
    out: dict[str, int] = {}
    try:
        import csv
        cands = [work_dir() / "shop_catalog_api.csv",
                 work_dir() / "data" / "shop_catalog_api.csv"]
        p = next((c for c in cands if c.is_file()), None)
        if p is not None:
            with p.open(encoding="utf-8-sig") as fp:
                for r in csv.DictReader(fp):
                    gid = (r.get("product_id") or "").strip()
                    if not gid:
                        continue
                    try:
                        out[gid] = int(float(r.get("sell_num") or 0))
                    except ValueError:
                        out[gid] = 0
    except Exception:
        out = {}
    _sales_cache = out
    return out


def _row_sales(item: dict) -> int:
    """一行的销量：优先按它自己的抖音商品ID查，查不到再用光合ID。"""
    idx = sales_index()
    for key in ("抖音商品ID", "光合商品ID"):
        gid = (item.get(key) or "").strip()
        if gid and gid in idx:
            return idx[gid]
    return -1


def build_map_data(rows: list[dict], *, fetched_at: float | None = None) -> dict:
    """将对应表原始行构造成内存/磁盘缓存结构（100% 保持归一化与同款多 ID 销量消歧）。"""
    entries: dict[str, dict] = {}
    dups: dict[str, list] = {}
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
            dups.setdefault(key, [entries[key]]).append(item)
        else:
            entries[key] = item
    # 同款号多条：默认取「总销量最高」的那条（有销量数据时），
    # 全都没有销量数据才退回原来的「有歧义，拒绝发布」。
    picked: dict[str, dict] = {}
    for key, group in dups.items():
        scored = [(_row_sales(it), it) for it in group + [entries[key]]]
        best_sell, best = max(scored, key=lambda t: t[0])
        if best_sell < 0:
            entries.pop(key, None)          # 没有销量可比 → 保持拒绝
        else:
            best = dict(best)
            best["销量"] = best_sell
            best["多ID数"] = len(group) + 1
            picked[key] = best
    entries.update(picked)
    ts = time.time() if fetched_at is None else float(fetched_at)
    return {
        "entries": entries,
        "dups": dups,
        "conflicts": {k: g for k, g in dups.items() if k not in picked},
        "count": len(rows),
        "fetched_at": ts,
    }


def _write_cache(data: dict) -> None:
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def prime_cache_from_rows(rows: list[dict]) -> dict:
    """用已读回的对应表原始行同时预热内存与本地磁盘缓存。"""
    global _cache
    data = build_map_data(rows)
    _write_cache(data)
    _cache = data
    return data


def _fetch_from_table() -> dict:
    rows = dws.read_table_rows(MAP_TABLE_ID, page_size=100, field_ids=MAP_READ_FIELDS)
    return build_map_data(rows)


def _read_cache() -> dict | None:
    try:
        if not CACHE_PATH.is_file():
            return None
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        if not _is_fresh(data):
            return None
        return data
    except Exception:
        return None


def load_map(refresh: bool = False, *, min_age_sec: float = 0.0) -> dict:
    global _cache
    if not refresh:
        if _is_fresh(_cache):
            return _cache  # type: ignore[return-value]
        _cache = None
        cached = _read_cache()
        if cached is not None:
            _cache = cached
            return cached
    elif min_age_sec > 0:
        if _within_age(_cache, min_age_sec):
            return _cache  # type: ignore[return-value]
        cached = _read_cache()
        if _within_age(cached, min_age_sec):
            _cache = cached
            return cached  # type: ignore[return-value]
    # 强刷失败时直接抛异常，绝不静默降级过期旧缓存。
    data = _fetch_from_table()
    _write_cache(data)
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


def candidates(kh: str) -> list[dict]:
    """这个款号在表里的所有行（同款多ID时不止一条）。"""
    data = load_map()
    key = _norm(kh)
    dups = (data.get("dups") or {}).get(key) or []
    if dups:
        return list(dups)
    entry = (data.get("entries") or {}).get(key)
    return [entry] if entry else []


def _best_for(rows: list[dict], platform: str) -> dict:
    """同款多行时按销量挑：先看该平台ID自己的销量，查不到用这一行的销量。"""
    if len(rows) <= 1:
        return rows[0]
    field = "光合商品ID" if platform == "tmall" else "抖音商品ID"
    idx = sales_index()

    def score(it: dict) -> tuple[int, int]:
        gid = (it.get(field) or "").strip()
        own = idx.get(gid, -1)
        return (own, _row_sales(it))

    return max(rows, key=score)


def goods_id_for(kh: str, platform: str) -> dict:
    """取某个平台要用的商品ID（只认对应表；同款多ID默认取总销量最高的那个）。"""
    rows = candidates(kh)
    if not rows:
        n = len((load_map().get("entries") or {}))
        return {"ok": False, "entry": {}, "id": "",
                "reason": f"款号 {kh} 不在商品对应表里（表里现有 {n} 个款号），拒绝发布；"
                          f"请先在「商品对应表」补上这个款号的淘宝ID与抖音ID"}
    if platform not in ("tmall", "douyin"):
        return {"ok": True, "entry": rows[0], "id": "", "reason": "该平台不挂商品"}

    key = "光合商品ID" if platform == "tmall" else "抖音商品ID"
    label = "光合商品ID" if platform == "tmall" else "抖音商品ID"
    entry = _best_for(rows, platform)
    gid = (entry.get(key) or "").strip()
    if not gid:
        return {"ok": False, "entry": entry, "id": "",
                "reason": f"商品对应表里款号 {kh} 没有{label}，拒绝发布；"
                          f"请先在「商品对应表」补上这个平台的商品ID"}
    why = f"款号 {kh} → {label}={gid}"
    if len(rows) > 1:
        sell = _row_sales(entry)
        why += (f"（同款 {len(rows)} 个商品ID，按总销量选"
                + (f"，销量 {sell}" if sell >= 0 else "，但没抓到销量，按表里第一条") + "）")
    return {"ok": True, "entry": entry, "id": gid, "reason": why}


def stats() -> str:
    data = load_map()
    picked = len(data.get("dups") or {}) - len(data.get("conflicts") or {})
    return (f"对应表款号 {len(data.get('entries') or {})} 个"
            + (f"，同款多ID 按销量自动选 {picked} 个" if picked > 0 else "")
            + (f"，无销量数据无法判定 {len(data.get('conflicts') or {})} 个"
               if data.get("conflicts") else ""))


def read_rows_raw() -> list[dict]:
    """读对应表的原始行（带 recordId 与业务所需 6 列单元格）。"""
    return dws.read_table_rows(MAP_TABLE_ID, page_size=100, field_ids=MAP_READ_FIELDS)


def write_map_rows(rows: list[dict], *, allow_write: bool = True) -> dict:
    return dws.write_rows(rows, MAP_TABLE_ID, allow_write=allow_write)
