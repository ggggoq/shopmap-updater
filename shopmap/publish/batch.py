# -*- coding: utf-8 -*-
"""批量定时排期的执行层：文件夹计数/校验 → 挑行 → 算时间 → 写「定时发布」列。

UI（② 素材导入页签）和命令行（--schedule-batch）都走这里，保证两边行为一致。

两条业务红线（用户要求）：
- 文件夹里**少于 N 条** → 拒绝，提示「文件夹内视频不足N条，还缺x条」；
- **多于 N 条** → 让用户确认「文件夹内视频为x条，自动取前N条」。
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from ..settings import MAIN_FIELD, MAIN_TABLE_ID, PLATFORM_FIELD
from .. import media_probe
from ..material_importer import is_invalid_ai_text, path_key as _norm
from . import rowstore as dws
from . import schedule as sched


def _tmall_media_issues_for_path(raw_path: str | Path | None) -> list[str]:
    """仅当本地文件真实存在且为常规文件时做淘宝光合硬规格核验；虚拟测试路径或 SMB 异常安全放行。"""
    raw = str(raw_path or "").strip()
    if not raw:
        return []
    try:
        p = Path(raw)
        is_reg = p.is_file()
    except OSError:
        return []
    if not is_reg:
        return []
    return list(media_probe.check_tmall_video(p))


def _tmall_media_issues_for_item(item) -> list[str]:
    """优先复用扫描已体检的 item.media_issues，否则仅对真实常规文件安全只读探测。"""
    existing = list(getattr(item, "media_issues", None) or ())
    if existing:
        return existing
    raw = getattr(item, "path", None) or getattr(item, "abs_path", "")
    return _tmall_media_issues_for_path(raw)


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
            media_issues = _tmall_media_issues_for_path(
                pl.get("视频") or dws.row_value(r, "视频路径")
            )
            if media_issues:
                skipped.append(((dws.row_value(r, "排序") or "").strip(),
                                "；".join(media_issues)))
                continue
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


_PUBLISHED_INDEX_FIELDS = (
    MAIN_FIELD["视频路径"],
    PLATFORM_FIELD["tmall"]["workid"],
    PLATFORM_FIELD["douyin"]["workid"],
)


def existing_index(*, published_only: bool = False) -> dict:
    """主表「视频路径」→ {rid, workid, row}，用来判断"已建行 / 已发过"。

    published_only=True 时仅查询视频路径与双平台作品 ID 三列，用于第 3 步扫描已发布清理，
    减少单页传输载荷与服务端耗时；默认读取全列以兼容排期预览等调用方。
    """
    rows = dws.read_rows(field_ids=list(_PUBLISHED_INDEX_FIELDS)) if published_only else dws.read_rows()
    out = {}
    for r in rows:
        v = dws.row_value(r, "视频路径")
        if not v:
            continue
        key = _norm(v)
        rid = r.get("recordId")
        if not rid or (key in out and out[key].get("rid") != rid):
            out[key] = {"ambiguous": True}
            continue
        out[key] = {"rid": rid,
                          "workid": dws.published_work_id(r),
                         "row": r}
    return out


def skip_published(items, index, *, delete):
    """只清理本次扫描到、且在主表唯一匹配到作品 ID 的文件。"""
    keep, skipped, retained = [], [], []
    for item in items:
        from ..lifecycle import checkpoint
        checkpoint()
        entry = index.get(_norm(item.abs_path), {})
        if not entry.get("workid") or entry.get("ambiguous"):
            keep.append(item)
            continue
        skipped.append(item.name)
        if not delete:
            retained.append(f"{item.name}（演练）")
            continue
        try:
            st = item.path.stat()
            if item.path.is_symlink() or (st.st_size, st.st_mtime) != (item.size, item.mtime):
                retained.append(f"{item.name}（文件已变更或为链接）")
                continue
            item.path.unlink()
        except FileNotFoundError:
            pass  # 同一文件已由另一实例清理
        except OSError as exc:
            retained.append(f"{item.name}（{exc.strerror or exc}）")
    return keep, skipped, retained


def _is_tmall_in_flight(row: dict) -> bool:
    """已提交光合正在核对/发布中的行，不能再卷入排期改写定时时间（会破坏复查指纹）。"""
    if not row:
        return False
    cells = row.get("cells") or {}
    pf = PLATFORM_FIELD["tmall"]
    status = dws._cell_to_text(cells.get(pf["status"])).strip()
    note = dws._cell_to_text(cells.get(pf["fail"])).strip()
    return (
        (status == "发布中" and note.startswith("光合提交起点 "))
        or (status == "需人工处理" and note.startswith("光合提交结果待核对："))
    )


def _is_corrupt_media_issue(issues: list[str]) -> bool:
    """判断视频体检问题是否属于硬损坏/缺少视频画面轨（任意平台均不可发布）。"""
    return any("损坏" in m or "缺少视频画面轨" in m for m in issues)


def build_from_scan(videos, per_day: int, base_date: str | None = None,
                    existing: dict | None = None, *,
                    require_tmall: bool = True,
                    allow_douyin_fallback: bool = False) -> dict:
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

    idx = existing if existing is not None else existing_index()
    tmall_ready: list[tuple] = []
    douyin_fallback: list[tuple] = []
    skipped = []
    for it in videos:
        ex = idx.get(_norm(it.abs_path)) or {}
        if ex.get("ambiguous"):
            raise BatchError(f"主表中该视频路径没有唯一行号，请先核对：{it.abs_path}")
        if not getattr(it, "hit", False):
            skipped.append((it.kuanhao or it.name, getattr(it, "note", "") or "缺商品主数据"))
            continue
        if ex.get("workid"):
            skipped.append((it.kuanhao or it.name, "已发过（表里有作品id）"))
            continue
        if require_tmall and _is_tmall_in_flight(ex.get("row") or {}):
            skipped.append((it.kuanhao or it.name, "已提交光合待核对（不重复排期）"))
            continue
        media_issues = _tmall_media_issues_for_item(it)
        if _is_corrupt_media_issue(media_issues):
            skipped.append((it.kuanhao or it.name, "；".join(media_issues)))
            continue
        g = it.goods or {}
        has_tb = bool(g.get("光合商品ID"))
        has_dy = bool(g.get("抖音商品ID"))
        if not require_tmall:
            if not has_dy:
                skipped.append((it.kuanhao or it.name, "缺抖音商品ID"))
                continue
            tmall_ready.append((it, False, media_issues, "只发抖音模式"))
            continue
        if has_tb and not media_issues:
            tmall_ready.append((it, True, [], ""))
            continue
        why = "缺光合商品ID" if not has_tb else "；".join(media_issues)
        if allow_douyin_fallback and has_dy:
            douyin_fallback.append((it, False, media_issues, why))
        else:
            skipped.append((it.kuanhao or it.name, why))

    publishable: list[tuple] = list(tmall_ready)
    if require_tmall and allow_douyin_fallback and douyin_fallback:
        if len(publishable) < per_day:
            need = per_day - len(publishable)
            publishable.extend(douyin_fallback[:need])
            for it, _ok, _mi, why in douyin_fallback[need:]:
                skipped.append((it.kuanhao or it.name, why))
        else:
            for it, _ok, _mi, why in douyin_fallback:
                skipped.append((it.kuanhao or it.name, why))

    if len(publishable) < per_day:
        detail = "；".join(f"{k}:{w}" for k, w in skipped[:3])
        plat_desc = "能发抖音" if not require_tmall else ("可排期" if allow_douyin_fallback else "能发光合")
        raise BatchError(
            f"这个文件夹里有 {len(publishable)} 个视频{plat_desc}，不够 {per_day} 条"
            + (f"（跳过：{detail}）" if detail else ""))

    day = sched.review_date(base_date)
    items, meta = [], []
    for seq, (it, tm_ok, _mi, tm_reason) in enumerate(publishable[:per_day], 1):
        ex = idx.get(_norm(it.abs_path)) or {}
        rid = ex.get("rid") or ("pending:" + it.abs_path)
        g = it.goods or {}
        label = f"{it.kuanhao} {(g.get('商品标题') or it.name)[:18]}"
        items.append((rid, str(seq), label))
        meta.append((it, ex, tm_ok, tm_reason))

    plan = sched.plan(items, day, per_day)
    from .. import activity, ailabel
    for p, (it, ex, tm_ok, tm_reason) in zip(plan, meta):
        g = it.goods or {}
        p["款号"] = (it.kuanhao or "").upper()
        p["视频"] = it.abs_path
        p["标题"] = (g.get("商品标题") or it.name or "").strip()
        p["待建行"] = not bool(ex.get("rid"))
        # 只要已有行还没发过，且图片列为空或文案为空/含 AI 缺图报错句，
        # 无论以前是否写过定时发布，都应允许补传主图并重跑 AI。
        old = ex.get("row") or {}
        has_pic = bool((old.get("cells") or {}).get(MAIN_FIELD["图片"]))
        texts = [dws.row_value(old, field) for field in ("标题", "正文", "话题")] if old else []
        p["待补主图"] = bool(old) and not has_pic
        p["待补文案"] = bool(old) and (not any(texts) or any(is_invalid_ai_text(t) for t in texts))
        p["光合可发"] = bool(tm_ok)
        p["光合原因"] = "" if tm_ok else (tm_reason or "不可发光合")
        if tm_ok:
            dy_ok = bool(g.get("抖音商品ID")) and bool(g.get("小黄车标题"))
        else:
            dy_ok = bool(g.get("抖音商品ID"))
        p["抖音可发"] = dy_ok
        p["抖音原因"] = "" if dy_ok else ("缺小黄车标题" if g.get("抖音商品ID") else "缺抖音商品")
        p["抖音原因全"] = p["抖音原因"]
        if tm_ok and dy_ok:
            p["平台"] = "光合 + 抖音"
        elif tm_ok:
            p["平台"] = "光合"
        else:
            p["平台"] = "抖音"
        labels = ailabel.current(ex.get("row") or {})
        p["_ai_t"] = bool(tm_ok) and ailabel.checked(labels.get("tmall"))
        p["_ai_d"] = bool(dy_ok) and ailabel.checked(labels.get("douyin"))
        try:
            p["关键词"] = activity.current(ex["row"]) if ex.get("row") else ""
        except Exception:  # noqa: BLE001 — 读不到就留空，别挡住排期
            p["关键词"] = ""

    return {"folder": "", "count": n, "per_day": per_day,
            "base_date": sched.fmt(sched.slots(day, 1)[0])[:10],
            "plan": plan, "info": info, "skipped": skipped,
            "from_scan": True}


def build_days(groups, per_day: int, base_date: str, existing=None, *,
               cleaned_folders=(), require_tmall: bool = True,
               manual_folders=()) -> dict:
    """同一次读表快照，按文件夹分别挑行；不让前一天跨夜的时间与后一天重合。"""
    if not 1 <= len(groups) <= 31 or not 1 <= per_day <= sched.MAX_PER_DAY:
        raise BatchError(f"请选择 1–31 天，每天 1–{sched.MAX_PER_DAY} 条")
    first = sched.review_date(base_date)
    index = existing_index() if existing is None else existing
    stride = (per_day * sched.SLOT_STEP_MIN + 1439) // 1440
    plan, days, all_skipped = [], [], []
    seen = set()
    manual_set = set(manual_folders or ())
    for number, (folder, items) in enumerate(groups, 1):
        day = first + timedelta(days=(number - 1) * stride)
        target = min(len(items), per_day) if folder in cleaned_folders else per_day
        try:
            day_res = (
                build_from_scan(
                    items, target, day.isoformat(), index,
                    require_tmall=require_tmall,
                    allow_douyin_fallback=(folder in manual_set),
                )
                if target else {"plan": [], "skipped": []}
            )
            rows = day_res["plan"]
            all_skipped.extend(day_res.get("skipped") or [])
        except BatchError as exc:
            raise BatchError(f"第 {number} 天 · {folder}：{exc}") from exc
        label = f"第 {number} 天 · {day:%m-%d}"
        days.append({"label": label, "date": day.isoformat(), "folder": str(folder), "count": len(rows)})
        for row in rows:
            if row["recordId"] in seen:
                raise BatchError(f"第 {number} 天重复使用同一条视频：{row['视频']}")
            seen.add(row["recordId"])
            row["day"] = number
            plan.append(row)
    return {"base_date": first.isoformat(), "per_day": per_day, "days": days, "plan": plan, "skipped": all_skipped}


def write_reviewed_plan(plan, keyword_pairs, ai_pairs):
    """一次提交各行确认的列，再向服务端独立读取，按 recordId 核对而非按返回顺序。"""
    from .. import activity, ailabel, dws_client as api
    from ..lifecycle import checkpoint
    checkpoint()

    time_field = MAIN_FIELD["定时发布"]
    keywords, labels = dict(keyword_pairs), dict(ai_pairs)
    kw_field = activity.field_id() if keywords else None
    ids = [row["recordId"] for row in plan]
    if len(set(ids)) != len(ids) or any(not rid or rid.startswith("pending:") for rid in ids):
        raise BatchError("排期里有重复或未建行的记录，请重新生成预览")
    if (keywords.keys() | labels.keys()) - set(ids):
        raise BatchError("批量设置与排期记录不一致，请重新生成预览")
    if len(plan) > api.WRITE_CHUNK:
        written = 0
        for start in range(0, len(plan), api.WRITE_CHUNK):
            group = plan[start:start + api.WRITE_CHUNK]
            group_ids = {r["recordId"] for r in group}
            written += write_reviewed_plan(
                group, [(k, v) for k, v in keywords.items() if k in group_ids],
                [(k, v) for k, v in labels.items() if k in group_ids])["written"]
        return {"written": written, "verified": True}
    stored = {}
    if labels and ailabel.FIELD:
        stored = {r["recordId"]: ailabel.current(r) for r in
                  api.read_records(list(labels), list(ailabel.FIELD.values()))}
    payload, expected = [], {}
    for row in plan:
        rid = row["recordId"]
        cells = {time_field: row["ms"]}
        want = {time_field: row["text"]}
        if rid in keywords:
            cells[kw_field] = want[kw_field] = keywords[rid]
        if rid in labels:
            cells.update(ailabel.diff_cells(stored.get(rid, {}), labels[rid]))
            for platform, field in ailabel.FIELD.items():
                want[field] = ailabel.NEED if labels[rid].get(platform) else ailabel.NO
        payload.append({"recordId": rid, "cells": cells})
        expected[rid] = want
    api.update_main_rows(payload)
    fields = list(dict.fromkeys(k for cells in expected.values() for k in cells))

    def _check(records):
        remaining = dict(expected)
        for record in records:
            rid = record.get("recordId")
            want = remaining.pop(rid, None)
            if want is None:
                continue
            cells = record.get("cells") or {}
            for field, value in want.items():
                actual = (dws._cmp_key(cells.get(field)) if field == time_field
                          else api.cell_to_text(cells.get(field)).strip())
                if actual != value:
                    return False, f"读回不一致：{rid} 字段 {field}，期望 {value!r}，实际 {actual!r}"
        if remaining:
            return False, f"写回后有 {len(remaining)} 行未能核对，首个行号：{next(iter(remaining))}"
        return True, None

    ok, detail = api.poll_records(ids, fields, _check)
    if not ok:
        raise BatchError(detail)
    return {"written": len(payload), "verified": True}


def write_reviewed_plan_with_retry(
    plan,
    keyword_pairs,
    ai_pairs,
    *,
    cancel_event=None,
    global_stop=None,
    retry_now_event=None,
    on_status=None,
    backoff_delays=(15, 30, 60, 120),
) -> dict:
    """带断网自动监控与差集对账的安全排期写回。

    遇可重试 DwsNetworkError 退避后先调用 poll_records 核对哪些 recordId 已写齐，
    仅重放尚未对齐的差集行，直至全部对齐或用户停止；不可重试错/校验错立即抛出。
    """
    from .. import activity, ailabel, dws_client as api
    from ..retry_monitor import RetryMonitor

    if not plan:
        return {"written": 0, "verified": True, "rounds": 0}

    time_field = MAIN_FIELD["定时发布"]
    keywords, labels = dict(keyword_pairs), dict(ai_pairs)
    ids = [row["recordId"] for row in plan]
    if len(set(ids)) != len(ids) or any(not rid or rid.startswith("pending:") for rid in ids):
        raise BatchError("排期里有重复或未建行的记录，请重新生成预览")
    if (keywords.keys() | labels.keys()) - set(ids):
        raise BatchError("批量设置与排期记录不一致，请重新生成预览")

    total = len(plan)
    monitor = RetryMonitor(
        "write_plan",
        "排期计划写回钉钉",
        total_count=total,
        backoff_delays=backoff_delays,
        on_status=on_status,
        cancel_event=cancel_event,
        global_stop=global_stop,
        retry_now_event=retry_now_event,
    )

    # 获取活动关键词列 ID（若涉及关键词且网络异常可安全退避重试）
    kw_field = None
    if keywords:
        while True:
            monitor.check_stopped()
            try:
                kw_field = activity.field_id()
                break
            except api.DwsError as exc:
                if not api.is_retryable_dws_error(exc):
                    monitor.emit("failed", done_count=0, retryable_count=0, reason=str(exc))
                    raise
                monitor.round_no += 1
                monitor.wait_next_round(
                    done_count=0,
                    retryable_count=total,
                    reason=f"读取活动关键词字段断网，等待重试：{exc}",
                )

    expected_all: dict[str, dict[str, str]] = {}
    for row in plan:
        rid = row["recordId"]
        want: dict[str, str] = {time_field: row["text"]}
        if rid in keywords and kw_field:
            want[kw_field] = keywords[rid]
        if rid in labels and ailabel.FIELD:
            for platform, field in ailabel.FIELD.items():
                want[field] = ailabel.NEED if labels[rid].get(platform) else ailabel.NO
        expected_all[rid] = want
    all_fields = list(dict.fromkeys(k for cells in expected_all.values() for k in cells))

    def _reconcile_unaligned(target_rows: list[dict]) -> list[dict]:
        target_ids = [r["recordId"] for r in target_rows]
        while True:
            monitor.check_stopped()
            monitor.emit(
                "reconciling",
                done_count=total - len(target_rows),
                retryable_count=len(target_rows),
                reason="正在对账已写齐的排期记录…",
            )
            unaligned_ids: list[str] = []

            def _diff_check(records):
                by_id = {rec.get("recordId"): (rec.get("cells") or {}) for rec in records if rec.get("recordId")}
                bad_ids = []
                for rid in target_ids:
                    want = expected_all[rid]
                    cells = by_id.get(rid)
                    if not isinstance(cells, dict):
                        bad_ids.append(rid)
                        continue
                    matched = True
                    for field, value in want.items():
                        actual = (
                            dws._cmp_key(cells.get(field))
                            if field == time_field
                            else api.cell_to_text(cells.get(field)).strip()
                        )
                        if actual != value:
                            matched = False
                            break
                    if not matched:
                        bad_ids.append(rid)
                unaligned_ids[:] = bad_ids
                return True, bad_ids

            try:
                api.poll_records(target_ids, all_fields, _diff_check, delays=(0,))
            except api.DwsError as exc:
                if not api.is_retryable_dws_error(exc):
                    monitor.emit("failed", done_count=total - len(target_rows), retryable_count=0, reason=str(exc))
                    raise
                monitor.wait_next_round(
                    done_count=total - len(target_rows),
                    retryable_count=len(target_rows),
                    reason=f"对账排期进度断网，等待重试：{exc}",
                )
                continue
            bad_set = set(unaligned_ids)
            return [r for r in target_rows if r["recordId"] in bad_set]

    pending_rows = list(plan)
    while pending_rows:
        monitor.check_stopped()
        monitor.round_no += 1
        monitor.emit(
            "running",
            done_count=total - len(pending_rows),
            retryable_count=len(pending_rows),
            reason=f"正在写回排期计划（剩余 {len(pending_rows)}/{total} 条）",
        )
        group = pending_rows[:api.WRITE_CHUNK]
        group_ids = {r["recordId"] for r in group}
        group_kw = [(k, v) for k, v in keywords.items() if k in group_ids]
        group_ai = [(k, v) for k, v in labels.items() if k in group_ids]
        try:
            write_reviewed_plan(group, group_kw, group_ai)
        except api.DwsError as exc:
            if not api.is_retryable_dws_error(exc):
                monitor.emit(
                    "failed",
                    done_count=total - len(pending_rows),
                    retryable_count=0,
                    reason=str(exc),
                )
                raise
            monitor.wait_next_round(
                done_count=total - len(pending_rows),
                retryable_count=len(pending_rows),
                reason=f"写回排期断网，等待对账后补写差集：{exc}",
            )
            remaining = _reconcile_unaligned(pending_rows)
            if len(remaining) < len(pending_rows):
                monitor.record_progress()
            pending_rows = remaining
            continue

        monitor.record_progress()
        pending_rows = pending_rows[len(group):]

    monitor.emit(
        "done",
        done_count=total,
        retryable_count=0,
        reason=f"排期计划已全部写回并核对（{total} 条）",
        active=False,
    )
    return {"written": total, "verified": True, "rounds": monitor.round_no}


def apply(plan: list[dict], *, commit: bool = False) -> dict:
    """把排期写进「定时发布」列；commit=False 时只返回计划（演练）。"""
    fid = MAIN_FIELD["定时发布"]
    payload = [{"recordId": p["recordId"], "cells": {fid: p["ms"]}} for p in plan]
    if not commit:
        return {"dry": True, "written": 0, "rows": len(payload)}

    from .. import dws_client as dws_api

    dws_api.update_main_rows(payload)

    # 独立读回核对（不拿退出码当成功；遇到同步延迟短退避重读）
    want = {p["recordId"]: p["text"] for p in plan}

    def _check(records):
        got = {}
        for r in records:
            got[r.get("recordId", "")] = dws._cmp_key((r.get("cells") or {}).get(fid))
        bad = {rid: {"期望": want[rid], "实际": got.get(rid, "(读不到)")}
               for rid in want if got.get(rid) != want[rid]}
        return (not bad), bad

    ok, bad = dws_api.poll_records(list(want), [fid], _check, table_id=MAIN_TABLE_ID)
    if not ok:
        raise BatchError(f"写回后读回不一致：{bad}")
    return {"dry": False, "written": len(payload), "verified": True}
