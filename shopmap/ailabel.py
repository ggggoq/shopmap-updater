# -*- coding: utf-8 -*-
"""「内容含 AI 生成」标注：光合 / 抖音 各一列（主表单选列）。

为什么要单独一个模块：
- 发布时到底声明不声明，执行器只认主表这两列（`光合AI标注` / `抖音AI标注`），
  值为「需要标注 / 不需要标注」；界面上勾的就是它，不做第二套判断。
- 默认值按定稿是**不标注**：表里空的行，界面显示为不勾；但空值会被写一次实际值，
  否则执行器读空值时会走它自己的保守默认（需要标注），和界面显示不一致。
"""
from __future__ import annotations

from . import dws_client as dws
from .settings import MAIN_FIELD, MAIN_TABLE_ID

NEED = "需要标注"
NO = "不需要标注"

# 平台 → 主表字段号（表里没有这一列时，对应平台就跳过，不瞎写）
FIELD: dict[str, str] = {}
for _key, _name in (("tmall", "光合AI标注"), ("douyin", "抖音AI标注")):
    _fid = MAIN_FIELD.get(_name)
    if _fid:
        FIELD[_key] = _fid


def current(row: dict) -> dict:
    """一行的原始标注值：{"tmall": "需要标注", "douyin": ""}"""
    cells = row.get("cells") or {}
    out = {}
    for key, fid in FIELD.items():
        out[key] = (dws.cell_to_text(cells.get(fid)) or "").strip()
    return out


def load() -> dict:
    """recordId -> 原始标注值。读不到就返回空表（界面按默认不标注显示）。"""
    try:
        rows = dws.read_table_rows(MAIN_TABLE_ID, page_size=100)
    except Exception:
        return {}
    return {r.get("recordId", ""): current(r)
            for r in rows if r.get("recordId")}


def load_for(record_ids) -> dict:
    """只读回这些行的标注值（生成排期时用，避免翻全表）。"""
    ids = [str(i) for i in (record_ids or []) if i and not str(i).startswith("pending:")]
    if not ids or not FIELD:
        return {}
    out = {}
    try:
        for r in dws.read_records(ids, list(FIELD.values())):
            out[r.get("recordId", "")] = current(r)
    except Exception:
        return {}
    return out


def checked(raw: str) -> bool:
    """界面勾选态：只有明确「需要标注」才勾上，空 = 不标注（定稿默认）。"""
    return (raw or "").strip() == NEED


def diff_cells(stored: dict, want: dict) -> dict:
    """要写的 cells：只列和表里现值不一样的（空值也算不一样，必须落一次实值）。"""
    cells = {}
    for key, fid in FIELD.items():
        val = NEED if want.get(key) else NO
        if (stored or {}).get(key, "") != val:
            cells[fid] = val
    return cells


def apply(pairs: list, *, commit: bool = False) -> dict:
    """pairs = [(recordId, {"tmall": bool, "douyin": bool}), ...]

    只写有差异的行/列；pending:xxx（还没建行的）跳过，等建行换到真实 id 再写。
    """
    todo = [(rid, want) for rid, want in pairs
            if rid and not str(rid).startswith("pending:")]
    if not todo or not FIELD:
        return {"written": 0, "skipped": len(pairs), "rows": 0}

    want_ids = [rid for rid, _ in todo]
    stored_map: dict[str, dict] = {}
    # 只读回这一批要写的行
    for r in dws.read_records(want_ids, list(FIELD.values())):
        stored_map[r.get("recordId", "")] = current(r)

    payload = []
    for rid, want in todo:
        cells = diff_cells(stored_map.get(rid, {}), want)
        if cells:
            payload.append({"recordId": rid, "cells": cells})
    if not payload:
        return {"written": 0, "skipped": len(todo), "rows": 0}
    if not commit:
        return {"dry": True, "written": 0, "rows": len(payload)}

    dws.update_main_rows(payload)

    want_back = {p["recordId"]: p["cells"] for p in payload}

    def _check(records):
        got = {r.get("recordId", ""): current(r) for r in records}
        bad = {}
        for rid, cells in want_back.items():
            cur = got.get(rid, {})
            for key, fid in FIELD.items():
                if fid in cells and cur.get(key) != cells[fid]:
                    bad.setdefault(rid, {})[key] = {"要": cells[fid], "实": cur.get(key) or "(空)"}
        return (not bad), bad

    ok, bad = dws.poll_records(list(want_back), list(FIELD.values()), _check, table_id=MAIN_TABLE_ID)
    if not ok:
        raise RuntimeError(f"AI 标注写入后读回不一致：{bad}")
    return {"dry": False, "written": len(payload), "verified": True,
            "rows": len(payload)}


def label_of(want: dict) -> str:
    """给日志/表格用的短文本：需要标注 / 不标注。"""
    return NEED if want.get("tmall") else NO
