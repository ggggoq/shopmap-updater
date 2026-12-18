"""商品对照表自动更新（增量）。

与执行器同一原则：**宁可不猜**。

更新语义（本程序最重要的约定，不要改）：
1. **只新增、只更新，绝不删除**。表里的行是人工审过的资产，程序无权删。
2. **只自动改"自动命中"的行**。凡是「多ID区分依据」写着"人工指定"的行，
   哪怕源数据变了也**只提示、不自动改**——因为那是你手动选过的。
3. **同货号多个抖音ID（撞车）一律不自动选**：
   - 表里已有该款号 → 保留你之前指定的那个，只在报告里提醒
   - 表里没有 → 不写入，列入「需人工指定」清单，等你选
4. 源数据里消失的款号（可能已下架）→ 只报告，不删除。
"""
from __future__ import annotations

import csv
import time
from pathlib import Path

from . import dws_client as dws
from . import map_client as pmc
from .settings import MANUAL_PREFIX, MAP_FIELD, log_dir, work_dir

DATA_DIR = work_dir()
UPDATE_LOG = log_dir() / "product_map_update.log"
PENDING_CSV = DATA_DIR / "product_map_pending_manual.csv"
CATALOG_CSV = DATA_DIR / "shop_catalog_api.csv"

AUTO_NOTE = "自动匹配"


def norm(s: str) -> str:
    return (s or "").strip().upper()


def read_taobao_source(xlsx: Path) -> dict:
    """读淘宝源表 → {归一款号: {"tb": 商品ID, "link":…, "cat":…, "pic":…}}

    列序（实测）：商品ID(淘宝) | 商品链接 | 淘宝类目 | 1:1主图 | 商家编码
    同一商家编码有多行时取第一条。
    """
    import openpyxl

    xlsx = Path(xlsx)
    if not xlsx.is_file():
        raise FileNotFoundError(f"淘宝源表不存在：{xlsx}")
    wb = openpyxl.load_workbook(xlsx, read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    out: dict[str, dict] = {}
    for i, row in enumerate(ws.iter_rows(values_only=True)):
        if i == 0 or not row or row[0] in (None, ""):
            continue
        tb_id = str(row[0]).strip()
        link = str(row[1]).strip() if len(row) > 1 and row[1] else ""
        cat = str(row[2]).strip() if len(row) > 2 and row[2] else ""
        pic = str(row[3]).strip() if len(row) > 3 and row[3] else ""
        code = norm(str(row[4])) if len(row) > 4 and row[4] else ""
        if not code or code in out:
            continue
        out[code] = {"tb": tb_id, "link": link, "cat": cat, "pic": pic}
    wb.close()
    return out


def read_current_map() -> dict:
    """读现有「商品对应表」→ {归一款号: {recordId, tb, dy, title, xhc, note, manual}}"""
    out: dict[str, dict] = {}
    for row in pmc.read_rows_raw():
        cells = row.get("cells") or {}
        kh = dws.cell_to_text(cells.get(MAP_FIELD["款号"])).strip()
        if not kh:
            continue
        note = dws.cell_to_text(cells.get(MAP_FIELD["多ID区分依据"])).strip()
        out[norm(kh)] = {
            "recordId": row.get("recordId", ""),
            "kh": kh,
            "tb": dws.cell_to_text(cells.get(MAP_FIELD["光合商品ID"])).strip(),
            "dy": dws.cell_to_text(cells.get(MAP_FIELD["抖音商品ID"])).strip(),
            "title": dws.cell_to_text(cells.get(MAP_FIELD["商品标题"])).strip(),
            "xhc": dws.cell_to_text(cells.get(MAP_FIELD["小黄车标题"])).strip(),
            "note": note,
            "manual": note.startswith(MANUAL_PREFIX),
        }
    return out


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

    for code, cands in sorted(catalog.items()):
        tb_id = taobao.get(code, {}).get("tb", "")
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
                adds.append({"kh": code, "tb": tb_id, "dy": best["id"],
                             "title": best["title"], "xhc": "", "note": note})
            elif cur["dy"] != best["id"]:
                if cur["manual"]:
                    manual_changed.append({"kh": code, "old": cur["dy"], "new": best["id"],
                                           "cands": [c["id"] for c in cands]})
                else:
                    updates.append({"recordId": cur["recordId"], "kh": code,
                                    "tb": tb_id or cur["tb"], "dy": best["id"],
                                    "title": best["title"] or cur["title"], "note": AUTO_NOTE})
            else:
                unchanged.append(code)
        else:
            ids = [c["id"] for c in cands]
            if cur is None:
                pending_manual.append({
                    "kh": code, "tb": tb_id,
                    "cands": [{"id": c["id"], "title": c["title"], "price": c["price"],
                                "sell": c["sell"], "pic": c["pic"]} for c in cands]})
            else:
                kept_manual.append({"kh": code, "dy": cur["dy"], "cands": ids})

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

        step(70, "计算变更计划…")
        catalog = read_catalog()
        say(f"抖店目录：{sum(len(v) for v in catalog.values())} 个商品 / {len(catalog)} 个货号")
        plan = build_plan(taobao, catalog, current)
        say(f"计划：新增 {len(plan['adds'])}，更新 {len(plan['updates'])}，"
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
            for start in range(0, len(rows), dws.WRITE_CHUNK):
                checkpoint()
                res = pmc.write_map_rows(rows[start:start + dws.WRITE_CHUNK], allow_write=True)
                written += res.get("written", 0)
                # 保留既有只读核对路径，退出不能跳过刚提交组的读回。
                read_current_map()
                say(f"已写入 {written}/{len(rows)} 行")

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
        after = read_current_map()
        say(f"更新后对照表：{len(after)} 个款号（更新前 {len(current)}）")

        step(100, "完成")
        report = {
            "ok": True, "seconds": round(time.time() - t0, 1),
            "before": len(current), "after": len(after),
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
