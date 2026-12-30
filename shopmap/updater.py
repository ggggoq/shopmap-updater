"""商品对照表自动更新（增量）。

与执行器同一原则：**宁可不猜**。

更新语义（本程序最重要的约定，不要改）：
1. **只新增、只更新，绝不删除**。表里的行是人工审过的资产，程序无权删。
2. **淘宝源表全量入表**：淘宝有的商品都应进入对照表——抖店唯一命中则同时写入抖音ID，
   抖店暂无则先写光合商品ID、抖音列留空待补充（后续抖店上架后再更新自动补齐）；
   已有行绝不因抖店缺失而清空原有抖音ID。
3. **只自动改"自动命中"的行**。凡是「多ID区分依据」写着"人工指定"且已有抖音ID的行，
   哪怕源数据变了也**只提示、不自动改**——因为那是你手动选过的。
4. **同货号多个抖音ID（撞车）一律不自动选**：
   - 表里已有且已指定抖音ID → 保留原抖音ID，列入撞车已指定（必要时补光合ID）
   - 表里没有（或抖音列仍空） → 若淘宝有则先写入光合商品ID、抖音列留空，同时列入「需人工指定」清单等你选
5. 源数据里消失的款号（可能已下架）→ 只报告，不删除。
"""
from __future__ import annotations

import csv
import time
from pathlib import Path

from . import dws_client as dws
from . import map_client as pmc
from .settings import MANUAL_PREFIX, MAP_FIELD, MAP_TABLE_ID, log_dir, work_dir

DATA_DIR = work_dir()
UPDATE_LOG = log_dir() / "product_map_update.log"
PENDING_CSV = DATA_DIR / "product_map_pending_manual.csv"
CATALOG_CSV = DATA_DIR / "shop_catalog_api.csv"

AUTO_NOTE = "自动匹配"


def norm(s: str) -> str:
    return (s or "").strip().upper()


def _cell_str(row: tuple, idx: int | None) -> str:
    if idx is None or idx < 0 or idx >= len(row):
        return ""
    v = row[idx]
    if v in (None, ""):
        return ""
    if isinstance(v, bool):
        return str(v).strip()
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _detect_taobao_columns(header: tuple) -> dict[str, int]:
    """按第 1 行表头名自动定位列索引，兼容新版 4 列及任意列序。"""
    cols: dict[str, int] = {}
    headers = [str(c or "").strip() for c in header]
    lowers = [h.lower() for h in headers]

    def _find(exact: tuple[str, ...], contains: tuple[str, ...]) -> int | None:
        for i, hl in enumerate(lowers):
            if hl in exact:
                return i
        for i, hl in enumerate(lowers):
            if any(k in hl for k in contains):
                return i
        return None

    tb = _find(
        ("商品id", "宝贝id", "淘宝商品id", "光合商品id", "商品id(淘宝)", "商品id（淘宝）"),
        ("商品id", "宝贝id"),
    )
    code = _find(
        ("商家编码", "货号", "款号", "商家货号"),
        ("商家编码", "商家货号", "货号", "款号"),
    )
    link = _find(("商品链接", "宝贝链接"), ("商品链接", "宝贝链接", "链接"))
    cat = _find(("淘宝类目", "类目"), ("淘宝类目", "类目"))
    pic = _find(("1:1主图", "1:1主图1", "主图"), ("1:1主图", "主图"))
    title = _find(("商品标题", "宝贝标题", "标题"), ("商品标题", "宝贝标题", "标题"))
    sku = _find(("sku id", "skuid", "sku编号", "sku编码"), ("sku id", "skuid"))

    if tb is not None:
        cols["tb"] = tb
    if code is not None:
        cols["code"] = code
    if link is not None:
        cols["link"] = link
    if cat is not None:
        cols["cat"] = cat
    if pic is not None:
        cols["pic"] = pic
    if title is not None:
        cols["title"] = title
    if sku is not None:
        cols["sku"] = sku
    return cols


def read_taobao_source(xlsx: Path) -> dict:
    """读淘宝源表 → {归一款号: {"tb": 商品ID, "link":…, "cat":…, "pic":…, "title":…}}

    优先按第 1 行表头自动识别列（兼容新版 4 列 `[商品ID, 1:1主图1, 标题, 商家编码]`
    与任意列序）；若第 1 行未命中标准表头且列数 >= 5，向后兼容旧 5 列位置
    （商品ID | 商品链接 | 淘宝类目 | 1:1主图 | 商家编码）。
    若源表包含「SKU ID」列且存在 SKU ID 为空的商品主行（一口价/SPU 行），
    则仅提取商品主行，避免把尺码/颜色级 SKU 编码（如 AF97104230120）误写入商品对应表。
    无法识别有效表头或解析出 0 个有效货号时抛出 ValueError，避免静默漏写淘宝 ID。
    同一商家编码有多行时取第一条。
    """
    import openpyxl

    xlsx = Path(xlsx)
    if not xlsx.is_file():
        raise FileNotFoundError(f"淘宝源表不存在：{xlsx}")
    wb = openpyxl.load_workbook(xlsx, read_only=True, data_only=True)
    try:
        ws = wb[wb.sheetnames[0]]
        row_iter = ws.iter_rows(values_only=True)
        header = next(row_iter, None)
        if not header:
            raise ValueError(f"淘宝源表为空，未读取到表头：{xlsx}")
        actual_headers = [str(c or "").strip() for c in header]
        cols = _detect_taobao_columns(header)
        if "tb" in cols and "code" in cols:
            tb_idx = cols["tb"]
            code_idx = cols["code"]
            link_idx = cols.get("link")
            cat_idx = cols.get("cat")
            pic_idx = cols.get("pic")
            title_idx = cols.get("title")
            sku_idx = cols.get("sku")
        elif not cols and len(header) >= 5:
            tb_idx, link_idx, cat_idx, pic_idx, code_idx = 0, 1, 2, 3, 4
            title_idx = None
            sku_idx = None
        else:
            missing = []
            if "tb" not in cols:
                missing.append("「商品ID」")
            if "code" not in cols:
                missing.append("「商家编码」")
            raise ValueError(
                f"淘宝源表缺少必需表头{''.join(missing)}列（需同时包含「商品ID」与「商家编码」）；"
                f"实际表头：{actual_headers}"
            )

        out: dict[str, dict] = {}
        fallback_out: dict[str, dict] = {}
        for row in row_iter:
            if not row:
                continue
            tb_id = _cell_str(row, tb_idx)
            if not tb_id:
                continue
            code = norm(_cell_str(row, code_idx))
            if not code:
                continue
            rec = {
                "tb": tb_id,
                "link": _cell_str(row, link_idx),
                "cat": _cell_str(row, cat_idx),
                "pic": _cell_str(row, pic_idx),
                "title": _cell_str(row, title_idx),
            }
            if sku_idx is not None and _cell_str(row, sku_idx):
                if code not in fallback_out:
                    fallback_out[code] = rec
                continue
            if code not in out:
                out[code] = rec
        if not out and fallback_out:
            out = fallback_out
        if not out:
            raise ValueError(
                f"淘宝源表未解析出任何有效货号（0 条），请检查表头与「商家编码」列是否为空；"
                f"实际表头：{actual_headers}"
            )
        return out
    finally:
        wb.close()


def _parse_map_rows(rows: list[dict], *, strict_unique: bool = False) -> dict:
    out: dict[str, dict] = {}
    dup_rids: dict[str, list[str]] = {}
    for row in rows:
        cells = row.get("cells") or {}
        kh = dws.cell_to_text(cells.get(MAP_FIELD["款号"])).strip()
        if not kh:
            continue
        code = norm(kh)
        rid = str(row.get("recordId") or "")
        if strict_unique and code in out and out[code].get("recordId") != rid:
            dup_rids.setdefault(code, [out[code].get("recordId", "")])
            if rid not in dup_rids[code]:
                dup_rids[code].append(rid)
        note = dws.cell_to_text(cells.get(MAP_FIELD["多ID区分依据"])).strip()
        out[code] = {
            "recordId": rid,
            "kh": kh,
            "tb": dws.cell_to_text(cells.get(MAP_FIELD["光合商品ID"])).strip(),
            "dy": dws.cell_to_text(cells.get(MAP_FIELD["抖音商品ID"])).strip(),
            "title": dws.cell_to_text(cells.get(MAP_FIELD["商品标题"])).strip(),
            "xhc": dws.cell_to_text(cells.get(MAP_FIELD["小黄车标题"])).strip(),
            "note": note,
            "manual": note.startswith(MANUAL_PREFIX),
        }
    if strict_unique and dup_rids:
        sample = "、".join(f"{k}({len(v)}行)" for k, v in sorted(dup_rids.items())[:5])
        raise dws.DwsError(f"商品对照表存在重复款号歧义（{sample}），已阻断自动写入，请先人工去重")
    return out


def read_current_map(*, prime_cache: bool = False, strict_unique: bool = False) -> dict:
    """读现有「商品对应表」→ {归一款号: {recordId, tb, dy, title, xhc, note, manual}}"""
    rows = pmc.read_rows_raw()
    if prime_cache:
        pmc.prime_cache_from_rows(rows)
    return _parse_map_rows(rows, strict_unique=strict_unique)


def read_catalog(catalog_csv: Path | None = None) -> dict:
    """读抖店目录 → {归一款号: [候选, ...]}（按销量降序）"""
    out: dict[str, list[dict]] = {}
    p = Path(catalog_csv) if catalog_csv else CATALOG_CSV
    if not p.is_file():
        raise FileNotFoundError(f"抖店目录不存在：{p}")
    with p.open(encoding="utf-8-sig") as fp:
        for r in csv.DictReader(fp):
            hh = norm(r.get("outer_id"))
            if not hh:
                continue
            out.setdefault(hh, []).append({
                "id": (r.get("product_id") or "").strip(),
                "title": (r.get("name") or "").strip(),
                "price": (r.get("price") or "").strip(),
                "pic": (r.get("pic") or "").strip(),
                "sell": int(r.get("sell_num") or 0),
            })
    for v in out.values():
        v.sort(key=lambda c: -c["sell"])
    return out


def build_plan(taobao: dict, catalog: dict, current: dict) -> dict:
    """对比源数据与现有对照表，生成增量变更计划（不写任何东西）。"""
    adds, updates, manual_changed = [], [], []
    pending_manual, kept_manual, unchanged, missing = [], [], [], []

    for code in sorted(set(taobao) | set(catalog)):
        tb_info = taobao.get(code) or {}
        tb_id = tb_info.get("tb", "")
        tb_title = tb_info.get("title", "")
        cands = catalog.get(code) or []
        cur = current.get(code)

        if len(cands) == 1:
            best = cands[0]
            if cur is None:
                # 抖音有、淘宝无的款号**也要入表**：表是完整主数据，
                # 光合那一路没有淘宝ID就发不了，由执行器按平台拦下并标
                # 【请更新商品对照表】——这比"不入表"更清楚（表里能看见这个款存在）。
                note = AUTO_NOTE
                if not tb_id:
                    note = AUTO_NOTE + "-抖店唯一命中（淘宝无对应商品，光合暂不可发）"
                adds.append({
                    "kh": code,
                    "tb": tb_id,
                    "dy": best["id"],
                    "title": best["title"] or tb_title,
                    "xhc": "",
                    "note": note,
                })
            elif cur["dy"] != best["id"]:
                if cur["manual"] and cur["dy"]:
                    manual_changed.append({
                        "kh": code,
                        "old": cur["dy"],
                        "new": best["id"],
                        "cands": [c["id"] for c in cands],
                    })
                else:
                    eff_tb = tb_id or cur["tb"]
                    note = AUTO_NOTE
                    if not eff_tb:
                        note = AUTO_NOTE + "-抖店唯一命中（淘宝无对应商品，光合暂不可发）"
                    updates.append({
                        "recordId": cur["recordId"],
                        "kh": code,
                        "tb": eff_tb,
                        "dy": best["id"],
                        "title": best["title"] or cur["title"] or tb_title,
                        "note": note,
                    })
            elif not cur["manual"] and not cur["tb"] and tb_id:
                updates.append({
                    "recordId": cur["recordId"],
                    "kh": code,
                    "tb": tb_id,
                    "dy": cur["dy"],
                    "title": best["title"] or cur["title"] or tb_title,
                    "note": AUTO_NOTE,
                })
            else:
                unchanged.append(code)
        elif len(cands) > 1:
            ids = [c["id"] for c in cands]
            pm_entry = {
                "kh": code,
                "tb": tb_id or (cur["tb"] if cur else ""),
                "cands": [
                    {
                        "id": c["id"],
                        "title": c["title"],
                        "price": c["price"],
                        "sell": c["sell"],
                        "pic": c["pic"],
                    }
                    for c in cands
                ],
            }
            if cur is None:
                if tb_id:
                    adds.append({
                        "kh": code,
                        "tb": tb_id,
                        "dy": "",
                        "title": tb_title,
                        "xhc": "",
                        "note": AUTO_NOTE + "-抖店多ID撞车（抖音ID待人工指定）",
                    })
                pending_manual.append(pm_entry)
            elif not cur["dy"]:
                pending_manual.append(pm_entry)
                if not cur["manual"] and not cur["tb"] and tb_id:
                    updates.append({
                        "recordId": cur["recordId"],
                        "kh": code,
                        "tb": tb_id,
                        "dy": "",
                        "title": cur["title"] or tb_title,
                        "note": cur["note"] or (AUTO_NOTE + "-抖店多ID撞车（抖音ID待人工指定）"),
                    })
            else:
                kept_manual.append({"kh": code, "dy": cur["dy"], "cands": ids})
                if not cur["manual"] and not cur["tb"] and tb_id:
                    updates.append({
                        "recordId": cur["recordId"],
                        "kh": code,
                        "tb": tb_id,
                        "dy": cur["dy"],
                        "title": cur["title"] or tb_title,
                        "note": cur["note"],
                    })
        else:
            # 淘宝有、抖店暂无：全量入表，抖音列留空待补充；已有行绝不清空原有抖音ID。
            if cur is None:
                if tb_id:
                    adds.append({
                        "kh": code,
                        "tb": tb_id,
                        "dy": "",
                        "title": tb_title,
                        "xhc": "",
                        "note": AUTO_NOTE + "-仅淘宝有（抖店暂无，抖音ID待补充）",
                    })
            elif not cur["manual"] and not cur["tb"] and tb_id:
                updates.append({
                    "recordId": cur["recordId"],
                    "kh": code,
                    "tb": tb_id,
                    "dy": cur["dy"],
                    "title": cur["title"] or tb_title,
                    "note": cur["note"],
                })
            else:
                unchanged.append(code)

    for code in current:
        if code not in catalog and code not in taobao:
            missing.append(code)

    return {"adds": adds, "updates": updates, "manual_changed": manual_changed,
            "pending_manual": pending_manual, "kept_manual": kept_manual,
            "unchanged": unchanged, "missing": missing}


def plan_to_rows(plan: dict) -> list[dict]:
    rows = []
    for a in plan["adds"]:
        rows.append({"cells": {
            MAP_FIELD["标题"]: a["kh"], MAP_FIELD["款号"]: a["kh"],
            MAP_FIELD["光合商品ID"]: a["tb"], MAP_FIELD["抖音商品ID"]: a["dy"],
            MAP_FIELD["商品标题"]: a["title"], MAP_FIELD["小黄车标题"]: a["xhc"],
            MAP_FIELD["多ID区分依据"]: a["note"],
        }})
    for u in plan["updates"]:
        rows.append({"recordId": u["recordId"], "cells": {
            MAP_FIELD["光合商品ID"]: u["tb"], MAP_FIELD["抖音商品ID"]: u["dy"],
            MAP_FIELD["商品标题"]: u["title"], MAP_FIELD["多ID区分依据"]: u["note"],
        }})
    return rows


def update(taobao_xlsx: Path, *, progress=None, log=None, dry_run: bool = False) -> dict:
    """跑一次增量更新。progress(text)/log(text) 为可选回调。"""
    t0 = time.time()
    lines: list[str] = []
    from .lifecycle import checkpoint, WorkStopped

    def say(msg: str) -> None:
        lines.append(msg)
        if log:
            log(msg)

    def step(pct: int, msg: str) -> None:
        if progress:
            progress(pct, msg)

    try:
        step(5, "检查环境…")
        st = dws.auth_status()
        if not st.get("authenticated"):
            raise RuntimeError(
                f"钉钉未登录（{st.get('corp_name') or '未知组织'}）。请先在命令行执行：dws auth login")

        step(15, "读取淘宝源表…")
        checkpoint()
        taobao = read_taobao_source(Path(taobao_xlsx))
        say(f"淘宝源表：{len(taobao)} 个货号")

        step(30, "读取现有对照表…")
        checkpoint()
        current = read_current_map()
        say(f"现有对照表：{len(current)} 个款号"
            f"（其中人工指定 {sum(1 for v in current.values() if v['manual'])} 个）")

        step(40, "抓取抖店商品目录…")
        checkpoint()
        from .catalog import scrape_catalog
        scrape_catalog(progress=lambda t: step(45, t), log=say)
        pmc.invalidate_sales_cache()

        step(70, "计算变更计划…")
        catalog = read_catalog()
        say(f"抖店目录：{sum(len(v) for v in catalog.values())} 个商品 / {len(catalog)} 个货号")
        plan = build_plan(taobao, catalog, current)
        tb_only_adds = sum(1 for a in plan["adds"] if a["tb"] and not a["dy"])
        say(f"计划：新增 {len(plan['adds'])}（其中仅淘宝待补抖音ID {tb_only_adds} 个），"
            f"更新 {len(plan['updates'])}，"
            f"需人工指定 {len(plan['pending_manual'])}，"
            f"人工指定行有变动 {len(plan['manual_changed'])}，"
            f"撞车但已指定 {len(plan['kept_manual'])}，未变 {len(plan['unchanged'])}")

        step(85, "写回对照表…")
        checkpoint()
        rows = plan_to_rows(plan)
        if dry_run:
            say("演练模式：不写表")
        else:
            written = 0
            wrote_any = False
            try:
                for start in range(0, len(rows), dws.WRITE_CHUNK):
                    checkpoint()
                    batch_rows = rows[start:start + dws.WRITE_CHUNK]
                    res = pmc.write_map_rows(batch_rows, allow_write=True)
                    wrote_any = True
                    written += res.get("written", 0)
                    # 仅按本批实际写入的 recordId 做 O(1) 精准窄读回核对，消除每 20 行扫全表的 O(N²) 瓶颈，
                    # 同时保持退出不能跳过刚提交组读回的契约。
                    created_ids = [str(x) for x in (res.get("created_ids") or []) if x]
                    updated_ids = [str(r["recordId"]) for r in batch_rows if r.get("recordId")]
                    batch_ids = list(dict.fromkeys([*created_ids, *updated_ids]))
                    if batch_ids:
                        dws.read_records(batch_ids, field_ids=pmc.MAP_READ_FIELDS, table_id=MAP_TABLE_ID)
                    say(f"已写入 {written}/{len(rows)} 行")
            finally:
                if wrote_any:
                    pmc.invalidate_cache()

        step(95, "生成报告…")
        if plan["pending_manual"]:
            with PENDING_CSV.open("w", encoding="utf-8-sig", newline="") as fp:
                w = csv.writer(fp)
                w.writerow(["款号", "淘宝商品ID", "候选序号", "抖音商品ID", "标题", "价格", "总销量"])
                for pm in plan["pending_manual"]:
                    for i, c in enumerate(pm["cands"], 1):
                        w.writerow([pm["kh"], pm["tb"], i, c["id"], c["title"], c["price"], c["sell"]])
            say(f"需人工指定的清单已写出：{PENDING_CSV}")

        step(99, "读回核对…")
        after = read_current_map(prime_cache=True)
        say(f"更新后对照表：{len(after)} 个款号（更新前 {len(current)}）")

        step(100, "完成")
        report = {
            "ok": True, "seconds": round(time.time() - t0, 1),
            "before": len(current), "after": len(after),
            "src_count": len(taobao),
            "adds": plan["adds"], "updates": plan["updates"],
            "pending_manual": plan["pending_manual"],
            "manual_changed": plan["manual_changed"],
            "kept_manual": plan["kept_manual"], "missing": plan["missing"],
            "lines": lines, "dry_run": dry_run,
        }
        try:
            UPDATE_LOG.write_text("\n".join(lines), encoding="utf-8")
        except Exception:
            pass
        return report
    except WorkStopped:
        lines.append("正在退出：当前组已收尾，后续对照表更新未启动。")
        UPDATE_LOG.write_text("\n".join(lines), encoding="utf-8")
        raise
    except Exception as exc:  # noqa: BLE001
        import traceback
        lines.append(f"❌ 失败：{type(exc).__name__}: {exc}")
        lines.append(traceback.format_exc()[-1500:])
        try:
            UPDATE_LOG.write_text("\n".join(lines), encoding="utf-8")
        except Exception:
            pass
        if progress:
            progress(100, f"失败：{exc}")
        raise


def update_with_retry(
    taobao_xlsx: Path,
    *,
    progress=None,
    log=None,
    dry_run: bool = False,
    cancel_event=None,
    global_stop=None,
    retry_now_event=None,
    on_status=None,
    create_cooldown_sec: float = 30.0,
    backoff_delays=(15, 30, 60, 120),
) -> dict:
    """带断网自动监控与对照表差集重算的安全更新入口。

    - 淘宝源表与抖店目录仅抓取/读取一次并常驻内存，断网重试绝不重复抓取抖店目录；
    - 写入对照表遇可重试 DwsNetworkError 时退避（含新增行时至少冷却 create_cooldown_sec），
      随后重新 read_current_map() + build_plan() 仅补写差集，确保对照表 0 重复款号。
    """
    t0 = time.time()
    lines: list[str] = []
    from .lifecycle import WorkStopped
    from .retry_monitor import RetryMonitor

    def say(msg: str) -> None:
        lines.append(msg)
        if log:
            log(msg)

    def step(pct: int, msg: str) -> None:
        if progress:
            progress(pct, msg)

    monitor = RetryMonitor(
        "map_update",
        "更新商品对照表",
        total_count=0,
        backoff_delays=backoff_delays,
        on_status=on_status,
        cancel_event=cancel_event,
        global_stop=global_stop,
        retry_now_event=retry_now_event,
    )

    def _call_read_retry(fn, label: str):
        while True:
            monitor.check_stopped()
            try:
                return fn()
            except dws.DwsError as exc:
                if not dws.is_retryable_dws_error(exc):
                    monitor.emit("failed", reason=str(exc))
                    raise
                monitor.round_no += 1
                say(f"{label}断网，等待重试：{exc}")
                monitor.wait_next_round(reason=f"{label}断网，等待重试：{exc}")

    try:
        step(5, "检查环境…")
        st = _call_read_retry(dws.auth_status, "检查钉钉登录态")
        if not st.get("authenticated"):
            raise RuntimeError(
                f"钉钉未登录（{st.get('corp_name') or '未知组织'}）。请先在命令行执行：dws auth login")

        step(15, "读取淘宝源表…")
        monitor.check_stopped()
        taobao = read_taobao_source(Path(taobao_xlsx))
        say(f"淘宝源表：{len(taobao)} 个货号")

        step(30, "读取现有对照表…")
        current = _call_read_retry(lambda: read_current_map(strict_unique=True), "读取现有对照表")
        before_count = len(current)
        say(f"现有对照表：{before_count} 个款号"
            f"（其中人工指定 {sum(1 for v in current.values() if v['manual'])} 个）")

        step(40, "抓取抖店商品目录…")
        monitor.check_stopped()
        from .catalog import scrape_catalog
        scrape_catalog(progress=lambda t: step(45, t), log=say)
        pmc.invalidate_sales_cache()

        step(70, "计算变更计划…")
        catalog = read_catalog()
        say(f"抖店目录：{sum(len(v) for v in catalog.values())} 个商品 / {len(catalog)} 个货号")
        initial_plan = build_plan(taobao, catalog, current)
        tb_only_adds = sum(1 for a in initial_plan["adds"] if a["tb"] and not a["dy"])
        say(f"计划：新增 {len(initial_plan['adds'])}（其中仅淘宝待补抖音ID {tb_only_adds} 个），"
            f"更新 {len(initial_plan['updates'])}，"
            f"需人工指定 {len(initial_plan['pending_manual'])}，"
            f"人工指定行有变动 {len(initial_plan['manual_changed'])}，"
            f"撞车但已指定 {len(initial_plan['kept_manual'])}，未变 {len(initial_plan['unchanged'])}")

        step(85, "写回对照表…")
        monitor.check_stopped()
        initial_rows = plan_to_rows(initial_plan)
        total_ops = len(initial_rows)
        monitor.total_count = total_ops

        if dry_run:
            say("演练模式：不写表")
        else:
            current_plan = initial_plan
            wrote_any = False
            chunk_size = max(1, int(dws.WRITE_CHUNK))
            try:
                while True:
                    monitor.check_stopped()
                    rows = plan_to_rows(current_plan)
                    if not rows:
                        break
                    monitor.round_no += 1
                    done_so_far = max(0, total_ops - len(rows))
                    monitor.emit(
                        "running",
                        done_count=done_so_far,
                        total_count=total_ops,
                        retryable_count=len(rows),
                        reason=f"正在写回对照表（剩余 {len(rows)}/{total_ops} 行）",
                    )

                    need_reconcile = False
                    for start in range(0, len(rows), chunk_size):
                        monitor.check_stopped()
                        batch_rows = rows[start:start + chunk_size]
                        has_creates = any(not r.get("recordId") for r in batch_rows)
                        try:
                            res = pmc.write_map_rows(batch_rows, allow_write=True)
                            wrote_any = True
                            created_ids = [str(x) for x in (res.get("created_ids") or []) if x]
                            updated_ids = [str(r["recordId"]) for r in batch_rows if r.get("recordId")]
                            batch_ids = list(dict.fromkeys([*created_ids, *updated_ids]))
                            if batch_ids:
                                dws.read_records(batch_ids, field_ids=pmc.MAP_READ_FIELDS, table_id=MAP_TABLE_ID)
                            monitor.record_progress()
                            done_now = min(total_ops, done_so_far + start + len(batch_rows))
                            say(f"已写入 {done_now}/{total_ops} 行")
                        except dws.DwsError as exc:
                            if not dws.is_retryable_dws_error(exc):
                                monitor.emit(
                                    "failed",
                                    done_count=done_so_far,
                                    total_count=total_ops,
                                    retryable_count=0,
                                    reason=str(exc),
                                )
                                raise
                            timeout_at = time.monotonic()
                            if has_creates:
                                chunk_size = max(1, min(10, int(dws.WRITE_CHUNK)))
                            cooldown_deadline = (
                                timeout_at + max(0.0, float(create_cooldown_sec))
                                if has_creates else timeout_at
                            )
                            say(f"写回对照表遇网络异常，等待后重新对账差集：{exc}")
                            # 路径 4：新增行超时走硬冷却门禁；冷却期内 retry_now 仅允许只读对账，
                            # 必须 read_started_at >= cooldown_deadline 之后新鲜读回重算差集才允许再次写表！
                            while True:
                                monitor.check_stopped()
                                rem_cool = cooldown_deadline - time.monotonic()
                                if rem_cool > 0.0 or not has_creates:
                                    monitor.wait_next_round(
                                        min_delay=max(0.0, rem_cool),
                                        done_count=done_so_far,
                                        total_count=total_ops,
                                        retryable_count=len(rows) - start,
                                        reason=f"写回对照表断网，等待冷却并重算差集：{exc}",
                                    )
                                monitor.emit(
                                    "reconciling",
                                    done_count=done_so_far,
                                    total_count=total_ops,
                                    retryable_count=len(rows) - start,
                                    reason="正在重读对照表并计算未落库差集…",
                                )
                                read_started_at = time.monotonic()
                                refreshed = _call_read_retry(
                                    lambda: read_current_map(strict_unique=True),
                                    "重读对照表对账",
                                )
                                next_plan = build_plan(taobao, catalog, refreshed)
                                next_rows = plan_to_rows(next_plan)
                                if len(next_rows) < len(rows):
                                    monitor.record_progress()
                                current_plan = next_plan
                                if not next_rows:
                                    break
                                if (not has_creates) or (read_started_at >= cooldown_deadline):
                                    break
                            need_reconcile = True
                            break
                    if not need_reconcile:
                        break
            finally:
                if wrote_any:
                    pmc.invalidate_cache()

        step(95, "生成报告…")
        if initial_plan["pending_manual"]:
            with PENDING_CSV.open("w", encoding="utf-8-sig", newline="") as fp:
                w = csv.writer(fp)
                w.writerow(["款号", "淘宝商品ID", "候选序号", "抖音商品ID", "标题", "价格", "总销量"])
                for pm in initial_plan["pending_manual"]:
                    for i, c in enumerate(pm["cands"], 1):
                        w.writerow([pm["kh"], pm["tb"], i, c["id"], c["title"], c["price"], c["sell"]])
            say(f"需人工指定的清单已写出：{PENDING_CSV}")

        step(99, "读回核对…")
        after = _call_read_retry(
            lambda: read_current_map(prime_cache=True, strict_unique=True),
            "更新后读回对照表",
        )
        say(f"更新后对照表：{len(after)} 个款号（更新前 {before_count}）")

        step(100, "完成")
        monitor.emit(
            "done",
            done_count=total_ops,
            total_count=total_ops,
            retryable_count=0,
            reason=f"对照表更新完成（共 {len(after)} 个款号）",
            active=False,
        )
        report = {
            "ok": True,
            "seconds": round(time.time() - t0, 1),
            "before": before_count,
            "after": len(after),
            "src_count": len(taobao),
            "adds": initial_plan["adds"],
            "updates": initial_plan["updates"],
            "pending_manual": initial_plan["pending_manual"],
            "manual_changed": initial_plan["manual_changed"],
            "kept_manual": initial_plan["kept_manual"],
            "missing": initial_plan["missing"],
            "lines": lines,
            "dry_run": dry_run,
            "rounds": monitor.round_no,
        }
        try:
            UPDATE_LOG.write_text("\n".join(lines), encoding="utf-8")
        except Exception:
            pass
        return report
    except WorkStopped:
        lines.append("正在退出：当前组已收尾，后续对照表更新未启动。")
        try:
            UPDATE_LOG.write_text("\n".join(lines), encoding="utf-8")
        except Exception:
            pass
        raise
    except Exception as exc:  # noqa: BLE001
        import traceback
        lines.append(f"❌ 失败：{type(exc).__name__}: {exc}")
        lines.append(traceback.format_exc()[-1500:])
        try:
            UPDATE_LOG.write_text("\n".join(lines), encoding="utf-8")
        except Exception:
            pass
        if progress:
            progress(100, f"失败：{exc}")
        raise


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="商品对照表自动更新（增量）")
    ap.add_argument("--taobao", required=True, help="淘宝源表 xlsx 路径")
    ap.add_argument("--dry-run", action="store_true", help="只算计划，不写表")
    a = ap.parse_args()
    rep = update(Path(a.taobao), dry_run=a.dry_run,
                 progress=lambda p, m: print(f"[{p}%] {m}"), log=lambda m: print("  " + m))
    print(f"\n新增 {len(rep['adds'])} / 更新 {len(rep['updates'])} / "
          f"需人工指定 {len(rep['pending_manual'])} / 人工指定行有变动 {len(rep['manual_changed'])}")
