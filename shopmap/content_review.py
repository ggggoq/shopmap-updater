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
            "视频": video,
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
    from .lifecycle import checkpoint
    checkpoint()
    if len(items) > dws_api.WRITE_CHUNK:
        ids = [item["recordId"] for item in items if item.get("recordId")]
        if len(ids) != len(set(ids)):
            raise dws_api.DwsError("更新前未得到唯一的行号，未提交")
        written = 0
        for start in range(0, len(items), dws_api.WRITE_CHUNK):
            # 每组写入+独立核对完整结束后，才允许开始下一组。
            written += save(items[start:start + dws_api.WRITE_CHUNK])["written"]
        return {"ok": True, "written": written, "verified": True}

    fid_t = MAIN_FIELD["标题"]
    fid_b = MAIN_FIELD["正文"]
    fid_tags = MAIN_FIELD["话题"]
    payload = []
    for it in items:
        if it.get("recordId"):
            cells = {fid_t: it["标题"], fid_b: it["正文"]}
            if "话题" in it:
                cells[fid_tags] = it["话题"]
            payload.append({"recordId": it["recordId"], "cells": cells})
    if not payload:
        return {"ok": True, "written": 0}
    dws_api.update_main_rows(payload)

    want = {r["recordId"]: {fid: str(val).strip() for fid, val in r["cells"].items()} for r in payload}

    def _check(records):
        got = {}
        for r in records:
            rid = r.get("recordId", "")
            if rid in want:
                got[rid] = {fid: dws_api.cell_to_text((r.get("cells") or {}).get(fid)).strip()
                            for fid in want[rid]}
        bad = {rid: {"期望": want[rid], "实际": got.get(rid, "(读不到)")}
               for rid in want if got.get(rid) != want[rid]}
        return (not bad), bad

    ok, bad = dws_api.poll_records(list(want), [fid_t, fid_b, fid_tags], _check, table_id=MAIN_TABLE_ID)
    if not ok:
        raise RuntimeError(f"写回后读回不一致：{bad}")
    return {"ok": True, "written": len(payload), "verified": True}


def save_with_retry(
    items: list[dict],
    *,
    cancel_event=None,
    global_stop=None,
    retry_now_event=None,
    on_status=None,
    backoff_delays=(15, 30, 60, 120),
) -> dict:
    """带断网自动监控与差集对账的安全文案保存：遇 DwsNetworkError 退避后读回核对，仅补写未对齐差集。"""
    from . import dws_client as dws_api
    from .retry_monitor import RetryMonitor

    valid = [it for it in (items or []) if it.get("recordId")]
    if not valid:
        return {"ok": True, "written": 0, "verified": True, "rounds": 0}
    ids = [it["recordId"] for it in valid]
    if len(ids) != len(set(ids)):
        raise dws_api.DwsError("更新前未得到唯一的行号，未提交")

    fid_t = MAIN_FIELD["标题"]
    fid_b = MAIN_FIELD["正文"]
    fid_tags = MAIN_FIELD["话题"]
    expected_all: dict[str, dict[str, str]] = {}
    for it in valid:
        want = {fid_t: str(it["标题"]).strip(), fid_b: str(it["正文"]).strip()}
        if "话题" in it:
            want[fid_tags] = str(it["话题"]).strip()
        expected_all[it["recordId"]] = want

    total = len(valid)
    monitor = RetryMonitor(
        "review_save",
        "文案修改保存钉钉",
        total_count=total,
        backoff_delays=backoff_delays,
        on_status=on_status,
        cancel_event=cancel_event,
        global_stop=global_stop,
        retry_now_event=retry_now_event,
    )

    def _reconcile_unaligned(target_items: list[dict]) -> list[dict]:
        target_ids = [it["recordId"] for it in target_items]
        while True:
            monitor.check_stopped()
            monitor.emit(
                "reconciling",
                done_count=total - len(target_items),
                retryable_count=len(target_items),
                reason="正在对账已保存的文案记录…",
            )
            unaligned_ids: list[str] = []

            def _diff_check(records):
                by_id = {r.get("recordId", ""): (r.get("cells") or {}) for r in records if r.get("recordId")}
                bad_ids = []
                for rid in target_ids:
                    want = expected_all[rid]
                    cells = by_id.get(rid)
                    if not isinstance(cells, dict):
                        bad_ids.append(rid)
                        continue
                    got = {fid: dws_api.cell_to_text(cells.get(fid)).strip() for fid in want}
                    if got != want:
                        bad_ids.append(rid)
                unaligned_ids[:] = bad_ids
                return True, bad_ids

            try:
                dws_api.poll_records(
                    target_ids, [fid_t, fid_b, fid_tags], _diff_check,
                    table_id=MAIN_TABLE_ID, delays=(0,),
                )
            except dws_api.DwsError as exc:
                if not dws_api.is_retryable_dws_error(exc):
                    monitor.emit("failed", done_count=total - len(target_items), retryable_count=0, reason=str(exc))
                    raise
                monitor.wait_next_round(
                    done_count=total - len(target_items),
                    retryable_count=len(target_items),
                    reason=f"对账文案保存进度断网，等待重试：{exc}",
                )
                continue
            bad_set = set(unaligned_ids)
            return [it for it in target_items if it["recordId"] in bad_set]

    pending_items = list(valid)
    while pending_items:
        monitor.check_stopped()
        monitor.round_no += 1
        monitor.emit(
            "running",
            done_count=total - len(pending_items),
            retryable_count=len(pending_items),
            reason=f"正在保存文案（剩余 {len(pending_items)}/{total} 条）",
        )
        group = pending_items[:dws_api.WRITE_CHUNK]
        try:
            save(group)
        except dws_api.DwsError as exc:
            if not dws_api.is_retryable_dws_error(exc):
                monitor.emit(
                    "failed",
                    done_count=total - len(pending_items),
                    retryable_count=0,
                    reason=str(exc),
                )
                raise
            monitor.wait_next_round(
                done_count=total - len(pending_items),
                retryable_count=len(pending_items),
                reason=f"保存文案遇网络异常，等待对账后补写差集：{exc}",
            )
            remaining = _reconcile_unaligned(pending_items)
            if len(remaining) < len(pending_items):
                monitor.record_progress()
            pending_items = remaining
            continue

        monitor.record_progress()
        pending_items = pending_items[len(group):]

    monitor.emit(
        "done",
        done_count=total,
        retryable_count=0,
        reason=f"文案修改已全部保存并核对（{total} 条）",
        active=False,
    )
    return {"ok": True, "written": total, "verified": True, "rounds": monitor.round_no}
