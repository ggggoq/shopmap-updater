# -*- coding: utf-8 -*-
"""批量定时排期的执行层：文件夹计数/校验 → 挑行 → 算时间 → 写「定时发布」列。

UI（② 素材导入页签）和命令行（--schedule-batch）都走这里，保证两边行为一致。

两条业务红线（用户要求）：
- 文件夹里**少于 N 条** → 拒绝，提示「文件夹内视频不足N条，还缺x条」；
- **多于 N 条** → 让用户确认「文件夹内视频为x条，自动取前N条」。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

from ..settings import MAIN_FIELD, MAIN_TABLE_ID
from . import rowstore as dws
from . import schedule as sched


class BatchError(Exception):
    pass


def douyin_tag(reason: str) -> str:
    """把 plan_for 的长原因压成界面上能放下的短标签（下拉框旁边只有一格宽度）。"""
    r = reason or ""
    if "作品id" in r:
        return "已发过"
    if "商品货号" in r:
        return "缺款号"
    if "没有抖音商品ID" in r or "抖音商品ID" in r:
        return "缺抖音商品"
    if "小黄车" in r:
        return "缺小黄车标题"
    if "商品对照表" in r:
        return "缺商品主数据"
    if "视频" in r:
        return "缺视频文件"
    return "不可用"


def folder_count(folder: str | Path) -> int:
    """文件夹里的视频条数（与导入用的是同一套扫描规则）。"""
    from ..material_importer import scan_folder

    p = Path(str(folder).strip())
    if not p.is_dir():
        raise BatchError(f"文件夹不可达：{p}")
    return len(scan_folder(p))


def check_folder(folder: str | Path, per_day: int) -> dict:
    """只做数量校验，返回 {count, enough, message}。

    message 是给对话框用的原话（UI 直接弹，CLI 直接打）。
    """
    return check_count(folder_count(folder), per_day)


def check_count(n: int, per_day: int) -> dict:
    if n < per_day:
        return {"count": n, "enough": False, "kind": "short",
                "message": f"文件夹内视频不足{per_day}条，还缺{per_day - n}条"}
    if n > per_day:
        return {"count": n, "enough": True, "kind": "over",
                "message": f"文件夹内视频为{n}条，自动取前{per_day}条，是否确认"}
    return {"count": n, "enough": True, "kind": "exact",
            "message": f"文件夹内视频为{n}条，正好{per_day}条"}


def _norm(p: str) -> str:
    return str(p or "").strip().replace("/", "\\").rstrip("\\").lower()


def rows_for_folder(folder: str | Path, rows: list[dict] | None = None) -> list[dict]:
    """主表里「视频路径」落在该文件夹下的行，按「排序」升序。"""
    rows = rows if rows is not None else dws.read_rows()
    base = _norm(folder)
    out = []
    for r in rows:
        vp = _norm(dws.row_value(r, "视频路径"))
        if vp and vp.startswith(base + "\\"):
            out.append(r)

    def _sort_key(r):
        raw = (dws.row_value(r, "排序") or "").strip()
        try:
            return (0, int(float(raw)))
        except ValueError:
            return (1, 0)

    return sorted(out, key=_sort_key)


def build(folder: str | Path, per_day: int, base_date: str | None = None,
          rows: list[dict] | None = None) -> dict:
    """生成排期计划（不写表）。

    只把时间点分配给**真正能发光合的行**（走 plan_for 的闸：有款号、在商品对应表里、
    没发过、有视频和标题）。否则会出现"第一格给了发不出去的行、白白浪费 07:00"。
    """
    from .executor import plan_for

    chk = check_folder(folder, per_day)
    if not chk["enough"]:
        raise BatchError(chk["message"])
    picked = rows_for_folder(folder, rows)
    if len(picked) < per_day:
        raise BatchError(
            f"表里只有 {len(picked)} 行来自这个文件夹，不够 {per_day} 条；"
            "请先点【开始导入】把这些视频写进主表，再生成排期")

    publishable, skipped = [], []
    for r in picked:
        pl = plan_for(r, "tmall", ignore_status=True)
        if pl.get("action") == "run":
            publishable.append(r)
        else:
            skipped.append(((dws.row_value(r, "排序") or "").strip(),
                            (pl.get("reason") or "")[:70]))
    if len(publishable) < per_day:
        detail = "；".join(f"排序{s}:{why}" for s, why in skipped[:3])
        raise BatchError(
            f"这个文件夹里有 {len(publishable)} 行能发光合，不够 {per_day} 条"
            + (f"（跳过的行：{detail}）" if detail else ""))

    day = sched.review_date(base_date)
    items = []
    for r in publishable:
        kh = (dws.row_value(r, "商品货号") or "").strip()
        title = (dws.row_value(r, "标题") or "").strip()
        items.append((r.get("recordId", ""), (dws.row_value(r, "排序") or "").strip(),
                      f"{kh or '-'} {title[:18]}"))
    plan = sched.plan(items, day, per_day)
    # 预览窗要显示主图，把款号带出去（plan[i] 与 publishable[i] 一一对应）
    from .executor import kuanhao_hint, plan_for as _plan_for
    for p, r in zip(plan, publishable[:per_day]):
        kh = (dws.row_value(r, "商品货号") or "").strip().upper()
        video = dws.row_value(r, "视频路径")
        p["款号"] = kh or kuanhao_hint(video)
        p["视频"] = video
        # 这行除了光合，抖音能不能也发（抖音挂车要商品链接+短标题，缺就发不了）
        dy_reason = ""
        try:
            _pl = _plan_for(r, "douyin", ignore_status=True)
            dy_ok = _pl.get("action") == "run"
            dy_reason = (_pl.get("reason") or "").strip()
        except Exception:  # noqa: BLE001
            dy_ok = False
            dy_reason = "校验失败"
        p["平台"] = "光合 + 抖音" if dy_ok else "光合"
        p["抖音可发"] = bool(dy_ok)
        p["抖音原因"] = "" if dy_ok else douyin_tag(dy_reason)
        p["抖音原因全"] = "" if dy_ok else dy_reason

        p["标题"] = (dws.row_value(r, "标题") or "").strip()
        # 预览窗里每行要能改「光合-活动关键词」，所以把当前值一起带出去
        try:
            from .. import activity
            p["关键词"] = activity.current(r)
        except Exception:  # noqa: BLE001 — 读不到就留空，别挡住排期
            p["关键词"] = ""
    return {"folder": str(folder), "count": chk["count"], "per_day": per_day,
            "base_date": sched.fmt(sched.slots(day, 1)[0])[:10],
            "plan": plan, "info": chk, "skipped": skipped}


def _existing_index() -> dict:
    """主表「视频路径」→ {rid, workid, row}，用来判断"已建行 / 已发过"。"""
    out = {}
    for r in dws.read_rows():
        v = dws.row_value(r, "视频路径")
        if not v:
            continue
        out[_norm(v)] = {"rid": r.get("recordId", ""),
                         "workid": (dws.row_value(r, "作品id") or "").strip(),
                         "row": r}
    return out


def build_from_scan(videos, per_day: int, base_date: str | None = None,
                    existing: dict | None = None) -> dict:
    """按**文件夹扫描结果**生成排期——不要求先导入主表。

    与 build() 的区别：行的来源是文件夹本身，而不是主表里"已经导入的行"。
    预览窗里确认（图 / 款号 / 平台 / 关键词 / 时间）后，点【写入表格】才建行并落库，
    所以 recordId 此时可能还不存在：未建行的用 "pending:<视频绝对路径>" 占位，
    真正写入时由 apply_plan() 建行、换成真实 recordId。
    """
    n = len(videos)
    if n < per_day:
        raise BatchError(f"文件夹内视频不足{per_day}条，还缺{per_day - n}条")
    if n > per_day:
        info = {"count": n, "enough": True, "kind": "over",
                "message": f"文件夹内视频为{n}条，自动取前{per_day}条，是否确认"}
    else:
        info = {"count": n, "enough": True, "kind": "exact",
                "message": f"文件夹内视频为{n}条，正好{per_day}条"}

    idx = existing if existing is not None else _existing_index()
    publishable, skipped = [], []
    for it in videos:
        ex = idx.get(_norm(it.abs_path)) or {}
        if not getattr(it, "hit", False):
            skipped.append((it.kuanhao or it.name, getattr(it, "note", "") or "缺商品主数据"))
            continue
        if ex.get("workid"):
            skipped.append((it.kuanhao or it.name, "已发过（表里有作品id）"))
            continue
        g = it.goods or {}
        if not g.get("光合商品ID"):
            skipped.append((it.kuanhao or it.name, "缺光合商品ID"))
            continue
        publishable.append(it)

    if len(publishable) < per_day:
        detail = "；".join(f"{k}:{w}" for k, w in skipped[:3])
        raise BatchError(
            f"这个文件夹里有 {len(publishable)} 个视频能发光合，不够 {per_day} 条"
            + (f"（跳过：{detail}）" if detail else ""))

    day = sched.review_date(base_date)
    items, meta = [], []
    for seq, it in enumerate(publishable[:per_day], 1):
        ex = idx.get(_norm(it.abs_path)) or {}
        rid = ex.get("rid") or ("pending:" + it.abs_path)
        g = it.goods or {}
        label = f"{it.kuanhao} {(g.get('商品标题') or it.name)[:18]}"
        items.append((rid, str(seq), label))
        meta.append((it, ex))

    plan = sched.plan(items, day, per_day)
    from .. import activity
    for p, (it, ex) in zip(plan, meta):
        g = it.goods or {}
        p["款号"] = (it.kuanhao or "").upper()
        p["视频"] = it.abs_path
        p["标题"] = (g.get("商品标题") or it.name or "").strip()
        p["待建行"] = not bool(ex.get("rid"))
        dy_ok = bool(g.get("抖音商品ID")) and bool(g.get("小黄车标题"))
        p["抖音可发"] = dy_ok
        p["抖音原因"] = "" if dy_ok else ("缺小黄车标题" if g.get("抖音商品ID") else "缺抖音商品")
        p["抖音原因全"] = p["抖音原因"]
        p["平台"] = "光合 + 抖音" if dy_ok else "光合"
        try:
            p["关键词"] = activity.current(ex["row"]) if ex.get("row") else ""
        except Exception:  # noqa: BLE001 — 读不到就留空，别挡住排期
            p["关键词"] = ""

    return {"folder": "", "count": n, "per_day": per_day,
            "base_date": sched.fmt(sched.slots(day, 1)[0])[:10],
            "plan": plan, "info": info, "skipped": skipped,
            "from_scan": True}


def apply(plan: list[dict], *, commit: bool = False) -> dict:
    """把排期写进「定时发布」列；commit=False 时只返回计划（演练）。"""
    fid = MAIN_FIELD["定时发布"]
    payload = [{"recordId": p["recordId"], "cells": {fid: p["ms"]}} for p in plan]
    if not commit:
        return {"dry": True, "written": 0, "rows": len(payload)}

    from .. import dws_client as dws_api

    dws_api.write_rows(payload, MAIN_TABLE_ID, allow_write=True)

    # 独立读回核对（不拿退出码当成功）
    want = {p["recordId"]: p["text"] for p in plan}
    got = {}
    # 只读回本批刚写入的行（不翻全表，也不把历史已发布的行读进来）
    for r in dws_api.read_records(list(want), [fid]):
        got[r.get("recordId", "")] = dws._cmp_key((r.get("cells") or {}).get(fid))
    bad = {rid: {"期望": want[rid], "实际": got.get(rid, "(读不到)")}
           for rid in want if got.get(rid) != want[rid]}
    if bad:
        raise BatchError(f"写回后读回不一致：{bad}")
    return {"dry": False, "written": len(payload), "verified": True}
