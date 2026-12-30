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
import time
from datetime import datetime, timedelta, timezone

from .. import dws_client as _dws
from ..settings import MAIN_FIELD, MAIN_TABLE_ID, PLATFORM_FIELD

# 与原 publish_executor/dws_client.py 同名，便于 executor 直接沿用
_cell_to_text = _dws.cell_to_text

# 避免每条视频发布前/后都重复启一次 `aitable field get`（25 行可省掉 50 次 dws 调用）
_FIELD_CACHE_TTL = 300.0
_field_cache: tuple[str, str, float, set[str]] | None = None
_READBACK_DELAYS = (0, 0.4, 1.0, 2.0)


def read_rows(*, field_ids: list[str] | None = None) -> list[dict]:
    """读分发主表的全部记录；可选传 field_ids 缩小单页传输载荷。"""
    if field_ids:
        return _dws.read_table_rows(MAIN_TABLE_ID, page_size=100, field_ids=field_ids)
    return _dws.read_table_rows(MAIN_TABLE_ID, page_size=100)


def row_value(row: dict, key: str) -> str:
    """按**列名**取单元格文本（列名 → fieldId 走 MAIN_FIELD）。"""
    fid = MAIN_FIELD.get(key, "")
    return _cell_to_text((row.get("cells") or {}).get(fid)).strip()


def published_work_id(row: dict) -> str:
    cells = row.get("cells") or {}
    for platform in ("tmall", "douyin"):
        field = PLATFORM_FIELD[platform]["workid"]
        value = _cell_to_text(cells.get(field)).strip()
        if value:
            return value
    return ""


def existing_field_ids(*, force: bool = False) -> set[str]:
    """主表里当前真实存在的 fieldId 集合（用户删过的列要剔除；带 5 分钟进程内缓存）。"""
    global _field_cache
    now = time.monotonic()
    if (not force and _field_cache is not None
            and _field_cache[0] == _dws.BASE_ID and _field_cache[1] == MAIN_TABLE_ID
            and now - _field_cache[2] < _FIELD_CACHE_TTL):
        return set(_field_cache[3])
    out = _dws.run(["aitable", "field", "get", "--base-id", _dws.BASE_ID,
                    "--table-id", MAIN_TABLE_ID])
    fields = ((out or {}).get("data") or {}).get("fields") or []
    ids = {f.get("fieldId") for f in fields if f.get("fieldId")}
    if ids:
        _field_cache = (_dws.BASE_ID, MAIN_TABLE_ID, now, set(ids))
    return ids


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


def write_cells(record_id: str, cells: dict, *, allow_write: bool, allow_replay: bool = True) -> dict:
    """按 fieldId 写回若干单元格。

    allow_write=False 时只返回计划、不落库（演练模式）。
    allow_replay=False 时：首次写入遇 DwsNetworkError 若读回未能确认目标字段全部落地，
    严禁底层盲目二次重放，直接重抛 DwsNetworkError 交由上层重新核验归属/work_id 后再决策。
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

    def _verify_once() -> tuple[bool, dict | None, dict | None]:
        for row in _dws.read_records([record_id], table_id=MAIN_TABLE_ID):
            if row.get("recordId") == record_id:
                got = row.get("cells") or {}
                mismatch = {
                    fid: {"期望": _cmp_key(val), "实际": _cmp_key(got.get(fid))}
                    for fid, val in cells.items()
                    if _cmp_key(got.get(fid, "")) != _cmp_key(val)
                }
                return (not mismatch), row, mismatch
        return False, None, None

    try:
        _dws.write_rows([{"recordId": record_id, "cells": cells}], MAIN_TABLE_ID,
                        allow_write=True)
    except _dws.DwsNetworkError:
        # 写回执丢失不代表服务端没写：先按退避只读核对目标值是否已落盘；
        # 读回本身遇网络抖动时不提前 break；若明确核查到服务端仍为旧值，才做 1 次幂等补写。
        confirmed_stale = False
        for delay in _dws.UPDATE_CONFIRM_DELAYS:
            if delay:
                time.sleep(delay)
            try:
                ok, row, _mismatch = _verify_once()
            except _dws.DwsNetworkError:
                continue
            except _dws.DwsError:
                break
            if ok and row is not None:
                return {"dry": False, "recordId": record_id, "verified": True,
                        "row": row, "skipped": list(dropped)}
            if row is not None:
                confirmed_stale = True
        if (not allow_replay) or (not confirmed_stale):
            raise
        _dws.write_rows([{"recordId": record_id, "cells": cells}], MAIN_TABLE_ID,
                        allow_write=True)

    # 只向服务端读回刚写的记录；遇到主从同步延迟时短退避重读，保留完整行供调用方使用。
    last_row: dict | None = None
    last_mismatch: dict | None = None
    for delay in _READBACK_DELAYS:
        if delay:
            time.sleep(delay)
        ok, row, mismatch = _verify_once()
        if ok and row is not None:
            return {"dry": False, "recordId": record_id, "verified": True,
                    "row": row, "skipped": list(dropped)}
        last_row, last_mismatch = row, mismatch
    if last_mismatch is not None:
        raise _dws.DwsError(f"记录 {record_id} 写回后读回不一致：{last_mismatch}", last_row)
    raise _dws.DwsError(f"写回后读不到记录 {record_id}")
