"""「检查内容标题&正文」的数据层：读主表 → 改 → 写回 → 独立读回核对。

为什么单独一层：发布前人工核对文案是流程里的关键闸门，
UI（review_gui）和命令行（--review）都要用同一套读写，别各写一遍。
"""
from __future__ import annotations

from .publish import rowstore as dws
from .settings import MAIN_FIELD, MAIN_TABLE_ID

TMALL_TITLE_MAX = 30     # 光合标题上限（platforms.py 同值）
TMALL_DESC_MAX = 1000    # 光合正文+话题上限


def _workid(row: dict, platform: str) -> str:
    """某平台的「作品id」单元格；列不存在时返回空串（老表可能没这列）。"""
    from . import dws_client
    from .settings import PLATFORM_FIELD

    fid = (PLATFORM_FIELD.get(platform) or {}).get("workid")
    if not fid:
        return ""
    return (dws_client.cell_to_text((row.get("cells") or {}).get(fid)) or "").strip()


def load() -> list[dict]:
    """待发布的行（有视频路径），按「排序」升序。

    返回给 UI 的扁平结构，改动只回写 标题/正文 两列。
    """
    rows = dws.read_rows()
    out = []
    for r in rows:
        video = (dws.row_value(r, "视频路径") or "").strip()
        if not video:
            continue
        from .publish.executor import kuanhao_hint

        raw_sort = (dws.row_value(r, "排序") or "").strip()
        try:
            key = (0, int(float(raw_sort)))
        except ValueError:
            key = (1, 0)
        out.append({
            "_key": key,
            "recordId": r.get("recordId", ""),
            "排序": raw_sort,
            "款号": (dws.row_value(r, "商品货号") or "").strip().upper() or kuanhao_hint(video),
            "定时": (dws.row_value(r, "定时发布") or "").replace("T", " ")[:16],
            "标题": (dws.row_value(r, "标题") or "").strip(),
            "正文": (dws.row_value(r, "正文") or "").strip(),
            "话题": (dws.row_value(r, "话题") or "").strip(),
            # 作品id 有值 = 这个平台已经发过，界面不再列出来（见 batchlog / review_gui）
            "作品id": _workid(r, "tmall"),
            "抖音作品id": _workid(r, "douyin"),
        })
    out.sort(key=lambda it: it["_key"])
    for it in out:
        it.pop("_key", None)
    return out


def save(items: list[dict]) -> dict:
    """items=[{recordId, 标题, 正文}] → 写回主表并读回核对。"""
    from . import dws_client as dws_api

    fid_t = MAIN_FIELD["标题"]
    fid_b = MAIN_FIELD["正文"]
    payload = [{"recordId": it["recordId"],
                "cells": {fid_t: it["标题"], fid_b: it["正文"]}}
               for it in items if it.get("recordId")]
    if not payload:
        return {"ok": True, "written": 0}
    dws_api.write_rows(payload, MAIN_TABLE_ID, allow_write=True)

    want = {it["recordId"]: (it["标题"].strip(), it["正文"].strip()) for it in items}
    got = {}
    # 只读回刚写的行
    for r in dws_api.read_records(list(want), [fid_t, fid_b]):
        got[r.get("recordId", "")] = ((dws.row_value(r, "标题") or "").strip(),
                                      (dws.row_value(r, "正文") or "").strip())
    bad = {rid: {"期望": want[rid], "实际": got.get(rid, "(读不到)")}
           for rid in want if got.get(rid) != want[rid]}
    if bad:
        raise RuntimeError(f"写回后读回不一致：{bad}")
    return {"ok": True, "written": len(payload), "verified": True}
