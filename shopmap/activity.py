# -*- coding: utf-8 -*-
"""光合「活动关键词」批量设置。

主表这一列是 singleSelect（当前 6 个选项），③ 发布时按行传给 mpau 的 `--activity-topic`。
留空的话 mpau 会**自动勾选平台推荐的第一张活动卡**——所以批量发布前应该显式填好。

提供两种批量方式：
- 全部设为同一个关键词；
- **轮流分配**：按选项顺序循环分给这些行，相邻行拿到不同关键词
  （只有 6 个选项，行数更多时必然是循环复用，做不到 25 行全不同）。
"""
from __future__ import annotations

from . import dws_client as dws
from .settings import MAIN_FIELD, MAIN_TABLE_ID

FIELD_KEY = "活动关键词"
_options: list[dict] | None = None


def field_id() -> str:
    return MAIN_FIELD[FIELD_KEY]


def options(force: bool = False) -> list[dict]:
    """读该单选字段的真实选项：[{"id":..., "name":...}]。"""
    global _options
    if _options is not None and not force:
        return _options
    out = dws.run(["aitable", "field", "get", "--base-id", dws.BASE_ID,
                   "--table-id", MAIN_TABLE_ID])
    fields = ((out or {}).get("data") or {}).get("fields") or []
    for f in fields:
        if f.get("fieldId") == field_id():
            cfg = f.get("config") or {}
            _options = [{"id": o.get("id"), "name": o.get("name")}
                        for o in (cfg.get("options") or []) if o.get("name")]
            return _options
    _options = []
    return _options


def names(force: bool = False) -> list[str]:
    return [o["name"] for o in options(force)]


def _sort_key(row: dict):
    raw = (dws.cell_to_text((row.get("cells") or {}).get(MAIN_FIELD["排序"])) or "").strip()
    try:
        return (0, int(float(raw)))
    except ValueError:
        return (1, 0)


def pending_rows(rows: list[dict] | None = None) -> list[dict]:
    """待设关键词的行：有视频路径、还没发过光合（无光合作品 id），按排序升序。"""
    rows = rows if rows is not None else dws.read_table_rows(MAIN_TABLE_ID, page_size=100)
    out = []
    for r in rows:
        cells = r.get("cells") or {}
        if not (dws.cell_to_text(cells.get(MAIN_FIELD["视频路径"])) or "").strip():
            continue
        if (dws.cell_to_text(cells.get(MAIN_FIELD["作品id"])) or "").strip():
            continue
        out.append(r)
    return sorted(out, key=_sort_key)


def current(row: dict) -> str:
    return (dws.cell_to_text((row.get("cells") or {}).get(field_id())) or "").strip()


def describe(rows: list[dict] | None = None) -> list[dict]:
    """给界面用的扁平结构。"""
    out = []
    for r in pending_rows(rows):
        cells = r.get("cells") or {}

        def val(key: str) -> str:
            fid = MAIN_FIELD.get(key)
            return (dws.cell_to_text(cells.get(fid)) or "").strip() if fid else ""

        when = val("定时发布").replace("T", " ")[:16]
        out.append({"recordId": r.get("recordId", ""), "排序": val("排序"),
                    "款号": val("商品货号") or "-", "标题": val("标题"),
                    "定时": when, "当前": current(r)})
    return out


def round_robin(rows: list[dict], pool: list[str]) -> list[tuple[str, str]]:
    """把 pool 里的关键词按顺序循环分配给 rows（同款号尽量挨着不同词）。"""
    pool = [p for p in pool if p]
    if not pool:
        return []
    return [(r.get("recordId", ""), pool[i % len(pool)]) for i, r in enumerate(rows)]


def apply(pairs: list[tuple[str, str]], *, commit: bool = False) -> dict:
    """写入若干行（recordId, 关键词名）；commit=False 只返回计划。"""
    fid = field_id()
    payload = [{"recordId": rid, "cells": {fid: name}} for rid, name in pairs if rid]
    if not payload:
        return {"dry": True, "written": 0}
    if not commit:
        return {"dry": True, "written": 0, "rows": len(payload)}

    dws.update_main_rows(payload)

    want = {rid: name for rid, name in pairs if rid}

    def _check(records):
        got = {r.get("recordId", ""): current(r) for r in records}
        bad = {rid: {"期望": want[rid], "实际": got.get(rid, "(读不到)")}
               for rid in want if got.get(rid) != want[rid]}
        return (not bad), bad

    ok, bad = dws.poll_records(list(want), [fid], _check, table_id=MAIN_TABLE_ID)
    if not ok:
        raise RuntimeError(f"写回后读回不一致：{bad}")
    return {"dry": False, "written": len(payload), "verified": True}