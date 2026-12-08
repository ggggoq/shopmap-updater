"""发布侧的「分发主表」读写适配层。

publish 包里的 executor 沿用原 publish_executor 的调用方式
（`dws.row_value(row, "标题")`、`dws.write_cells(rid, cells, allow_write=True)`），
这里用一层适配把它们落到 shopmap 的 dws_client 上，避免两边各写一套。

比原实现多了两件事（都是踩过的坑）：
- 写回前按服务端**真实存在的字段**过滤：用户删过列，服务端不报错但静默忽略。
- 写完独立读回核对，不拿退出码当成功。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from .. import dws_client as _dws
from ..settings import MAIN_FIELD, MAIN_TABLE_ID

# 与原 publish_executor/dws_client.py 同名，便于 executor 直接沿用
_cell_to_text = _dws.cell_to_text


def read_rows() -> list[dict]:
    """读分发主表的全部记录。"""
    return _dws.read_table_rows(MAIN_TABLE_ID, page_size=100)


def row_value(row: dict, key: str) -> str:
    """按**列名**取单元格文本（列名 → fieldId 走 MAIN_FIELD）。"""
    fid = MAIN_FIELD.get(key, "")
    return _cell_to_text((row.get("cells") or {}).get(fid)).strip()


def existing_field_ids() -> set[str]:
    """主表里当前真实存在的 fieldId 集合（用户删过的列要剔除）。"""
    out = _dws.run(["aitable", "field", "get", "--base-id", _dws.BASE_ID,
                    "--table-id", MAIN_TABLE_ID])
    fields = ((out or {}).get("data") or {}).get("fields") or []
    return {f.get("fieldId") for f in fields if f.get("fieldId")}


def _cmp_key(val) -> str:
    """把待写值与读回值归一到可比较的形式。

    实测：date 字段写毫秒时间戳，读回是 '2026-11-23T18:44:00+08:00'；
    直接比字符串会把写成功误判成不一致。
    纯数字不等于时间戳：光合作品ID 就是 15 位数字（实测把 fromtimestamp 直接撑爆）。
    """
    s = _cell_to_text(val).strip()
    if s.isdigit() and len(s) >= 10:
        ts = int(s) / 1000 if len(s) >= 13 else int(s)
        try:
            dt = datetime.fromtimestamp(ts, timezone(timedelta(hours=8)))
        except (OSError, OverflowError, ValueError):
            return s
        if not (1990 <= dt.year <= 2100):
            return s
        return dt.strftime("%Y-%m-%d %H:%M")
    m = re.match(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", s)
    if m:
        return f"{m.group(1)} {m.group(2)}"
    return s


def write_cells(record_id: str, cells: dict, *, allow_write: bool) -> dict:
    """按 fieldId 写回若干单元格。

    allow_write=False 时只返回计划、不落库（演练模式）。
    """
    if not allow_write:
        return {"dry": True, "recordId": record_id, "cells": cells}

    # 写前按服务端真实字段过滤：已删除的列会被静默忽略，必须自己剔除
    try:
        alive = existing_field_ids()
    except Exception:
        alive = set()
    dropped = {fid: v for fid, v in cells.items() if alive and fid not in alive}
    if dropped:
        print(f"   [注意] 以下列在表里已不存在，已跳过（未写）：{list(dropped)}")
        cells = {fid: v for fid, v in cells.items() if fid not in dropped}
    if not cells:
        return {"dry": False, "recordId": record_id, "verified": True,
                "skipped": list(dropped)}

    _dws.write_rows([{"recordId": record_id, "cells": cells}], MAIN_TABLE_ID,
                    allow_write=True)

    # 只向服务端读回刚写的记录；保留完整行供调用方使用。
    for row in _dws.read_records([record_id], table_id=MAIN_TABLE_ID):
        if row.get("recordId") == record_id:
            got = row.get("cells") or {}
            mismatch = {
                fid: {"期望": _cmp_key(val), "实际": _cmp_key(got.get(fid))}
                for fid, val in cells.items()
                if _cmp_key(got.get(fid, "")) != _cmp_key(val)
            }
            if mismatch:
                raise _dws.DwsError(f"记录 {record_id} 写回后读回不一致：{mismatch}", row)
            return {"dry": False, "recordId": record_id, "verified": True,
                    "row": row, "skipped": list(dropped)}
    raise _dws.DwsError(f"写回后读不到记录 {record_id}")
