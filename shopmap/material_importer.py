"""素材批量导入：扫描一个文件夹 → 按文件名里的款号查「商品对应表」→ 写入分发主表。

解决的痛点：素材都在同一个文件夹（共享盘），逐行手抄绝对路径和商品ID 又慢又容易错。

规则（和执行器同一套"宁可不猜"）：
- **一个视频一行**（同一个款号有多个切片，就有多行）。
- 商品ID **只从「商品对应表」查**，不猜、不用主表里手填的列。
- 款号在对应表里查不到 → **照样写这一行**（视频路径照写），但：
    - 商品ID 两列留空
    - 三个平台的「失败原因」列写 **【请更新商品对照表】** + 具体缺哪个款号
  这样表里一眼能扫出哪些行还缺商品主数据。
- 款号在对应表里有、但缺某个平台的ID（例如只有抖音没有淘宝）→
  只填有值的那个平台列，另一个留空，并在失败原因里说明。
- **重复导入保护**：主表里已存在相同「视频绝对路径」的行会**更新**而不是新建，
  所以「先导入 → 后补对照表 → 再跑一次」能自动补齐，不会灌重复行。

命名约定：视频文件名以款号开头（KF95497432 (2).mp4 / YF96400660 (5).mp4 …），
款号形态为「1~3 个字母 + 6~9 位数字」。
"""
from __future__ import annotations

import csv
import re
import shutil
import subprocess
import tempfile
import urllib.request
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from . import dws_client as dws
from . import map_client as pmc
from .settings import BASE_ID, MAIN_FIELD, MAIN_TABLE_ID, NO_WINDOW, bundled_dws_paths, dws_binary, work_dir

# 款号：1~3 字母 + 6~9 数字
KH_RE = re.compile(r"^([A-Z]{1,3}\d{6,9})")
# 文件名里的序号：KF95497432 (2).mp4 → 2
SEQ_RE = re.compile(r"\((\d+)\)\s*$")

VIDEO_EXTS = (".mp4", ".mov", ".m4v")

# 三个平台的「失败原因」列。
# 小红书 2026-11-30 起改为手动发布，程序不再负责它，
# 所以**不往小红书那列写任何东西**（更新行时顺手清空旧内容，免得留过时信息误导人工发布）。
FAIL_FIELDS = [
    MAIN_FIELD["光合失败原因"],
    MAIN_FIELD["抖音失败原因"],
]
XHS_FAIL_FIELD = MAIN_FIELD["小红书失败原因"]


@dataclass
class VideoItem:
    path: Path
    name: str
    kuanhao: str = ""
    seq: int = 0
    size: int = 0
    mtime: float = 0.0
    goods: dict = field(default_factory=dict)
    hit: bool = False
    note: str = ""

    @property
    def abs_path(self) -> str:
        return str(self.path)


def _natural_key(item: "VideoItem"):
    """按 款号 + 序号 排序（KF95497432 (2) 在 (3) 前，(10) 也在 (9) 后面）。"""
    return (item.kuanhao, item.seq, item.name.lower())


def scan_folder(folder: Path, recursive: bool = False) -> list[VideoItem]:
    """扫描文件夹里的视频，按文件名提取款号。"""
    folder = Path(folder)
    if not folder.is_dir():
        raise FileNotFoundError(f"文件夹不存在或不可达：{folder}")
    it = folder.rglob("*") if recursive else folder.glob("*")
    out: list[VideoItem] = []
    for p in it:
        if not p.is_file() or p.suffix.lower() not in VIDEO_EXTS:
            continue
        m = KH_RE.match(p.stem.strip().upper())
        s = SEQ_RE.search(p.stem)
        st = p.stat()
        out.append(VideoItem(
            path=p, name=p.name,
            kuanhao=m.group(1) if m else "",
            seq=int(s.group(1)) if s else 0,
            size=st.st_size, mtime=st.st_mtime,
        ))
    out.sort(key=_natural_key)
    return out


def resolve_goods(items: list[VideoItem], progress=None) -> dict:
    """按款号查「商品对应表」，返回 {款号: {ok, entry, reason}}。

    progress(i, n, 款号)：每查完一个款号回调一次。这一步要读对照表、可能要联网，
    是最慢的一段，界面必须能显示「第几个 / 共几个」，否则看着像卡死。
    """
    res: dict[str, dict] = {}
    khs = sorted({i.kuanhao for i in items if i.kuanhao})
    for i, kh in enumerate(khs, 1):
        hit = pmc.lookup(kh)
        # 同款号多商品：两个平台各自按销量挑，不能拿一条记录顶两个平台
        if hit.get("ok"):
            entry = dict(hit.get("entry") or {})
            for plat, field in (("tmall", "光合商品ID"), ("douyin", "抖音商品ID")):
                g = pmc.goods_id_for(kh, plat)
                if g.get("ok") and g.get("id"):
                    entry[field] = g["id"]
            hit = {"ok": True, "entry": entry, "reason": hit.get("reason")}
        res[kh] = hit
        if progress:
            try:
                progress(i, len(khs), kh)
            except Exception:
                pass
    return res


def annotate(items: list[VideoItem], goods: dict) -> None:
    """把查表结果写回每个 item。"""
    for it in items:
        if not it.kuanhao:
            it.hit = False
            it.note = ("【请更新商品对照表】文件名开头没有款号（形如 KF95497432 (2).mp4），"
                       "无法定位商品")
            continue
        g = goods.get(it.kuanhao)
        if not g:
            it.hit = False
            it.note = f"【请更新商品对照表】款号 {it.kuanhao} 不在商品对应表里"
            continue
        if not g.get("ok"):
            it.hit = False
            it.note = f"【请更新商品对照表】{g.get('reason')}"
            continue
        it.hit = True
        it.goods = g.get("entry") or {}
        e = it.goods
        miss = []
        if not e.get("光合商品ID"):
            miss.append("光合商品ID")
        if not e.get("抖音商品ID"):
            miss.append("抖音商品ID")
        if miss:
            it.note = ("【请更新商品对照表】款号 " + it.kuanhao +
                       " 在表里缺 " + "、".join(miss) + "，该平台暂时发不了")
        else:
            it.note = ""


def existing_paths() -> dict:
    """主表里已有的「视频绝对路径」→ recordId（用于重复导入保护）。"""
    out: dict[str, str] = {}
    for row in dws.read_table_rows(MAIN_TABLE_ID):
        cells = row.get("cells") or {}
        v = dws.cell_to_text(cells.get(MAIN_FIELD["视频路径"])).strip()
        if v:
            out[v] = row.get("recordId", "")
    return out


def build_cells(it: VideoItem) -> dict:
    """这一行要写进主表的单元格。"""
    cells = {
        MAIN_FIELD["视频路径"]: it.abs_path,
        MAIN_FIELD["商品货号"]: it.kuanhao,
    }
    if it.hit:
        e = it.goods
        if e.get("光合商品ID"):
            cells[MAIN_FIELD["光合商品ID"]] = e["光合商品ID"]
        if e.get("抖音商品ID"):
            cells[MAIN_FIELD["抖音商品编号"]] = e["抖音商品ID"]
        if e.get("小黄车标题"):
            cells[MAIN_FIELD["抖音小黄车标题"]] = e["小黄车标题"]
    return cells


def _cells_with_note(it: VideoItem) -> dict:
    cells = build_cells(it)
    if it.note:
        for fid in FAIL_FIELDS:
            cells[fid] = it.note[:900]
    # 小红书改为手动发布：程序不管它，那一列保持为空（别留旧提示误导人工发布）
    cells[XHS_FAIL_FIELD] = ""
    return cells


def import_items(items: list[VideoItem], *, dry_run: bool = True) -> dict:
    """把选中的视频写进主表（每个视频一行）。

    已存在相同「视频绝对路径」的行 → **更新**那一行（补商品ID/主图），不重复建行。
    rid_by_path 只包含本次输入中已确定 recordId 的路径；预演时仅包含已有行。
    """
    dup = existing_paths()
    plan, updates = [], []
    for it in items:
        if it.abs_path in dup:
            updates.append((dup[it.abs_path], it))
        else:
            plan.append(it)

    created = 0
    new_ids: list[str] = []
    new_aligned: list[str] = []
    rid_by_path = {it.abs_path: rid for rid, it in updates if rid}
    if not dry_run:
        if plan:
            res = dws.write_rows([{"cells": _cells_with_note(it)} for it in plan],
                                 MAIN_TABLE_ID, allow_write=True)
            created = res.get("written", len(plan))
            # 按路径独立回读，不依赖 create 回执或记录顺序。
            path2rid = existing_paths()
            new_aligned = [path2rid.get(it.abs_path, "") for it in plan]
            new_ids = [r for r in new_aligned if r]
            # new_aligned 有空串占位，和 plan 配对时不会因中间缺行而错位。
            rid_by_path.update((it.abs_path, rid) for it, rid in zip(plan, new_aligned) if rid)
        # 一次命令只更新不同记录；若输入两次命中同一行，仍按原顺序分别提交。
        batch = []
        seen = set()
        for rid, it in updates:
            if batch and (len(batch) >= 40 or rid in seen or not rid):
                dws.write_rows(batch, MAIN_TABLE_ID, allow_write=True)
                batch.clear()
                seen.clear()
            batch.append({"recordId": rid, "cells": _cells_with_note(it)})
            seen.add(rid)
        if batch:
            dws.write_rows(batch, MAIN_TABLE_ID, allow_write=True)
    return {"planned": len(plan), "updated": len(updates),
            "created": created, "dry_run": dry_run,
            "plan": plan, "updates": updates,
            "new_ids": new_ids, "new_aligned": new_aligned, "rid_by_path": rid_by_path}


# ---------------- 主图（抖店主图） ----------------

def _read_catalog_csv() -> dict:
    """读本地抖店目录快照 → {款号: 主图URL}。"""
    out: dict[str, str] = {}
    p = work_dir() / "shop_catalog_api.csv"
    if p.is_file():
        with p.open(encoding="utf-8-sig") as fp:
            for r in csv.DictReader(fp):
                kh = (r.get("outer_id") or "").strip().upper()
                if kh and kh not in out and (r.get("pic") or "").strip():
                    out[kh] = r["pic"].strip()
    return out


def catalog_pics(auto_fetch: bool = True, log=None, progress=None) -> dict:
    """款号 → 抖店主图 URL（读本地抖店目录快照）。

    快照不存在时**自动抓一次**——否则 exe 首次运行时没有主图可传，
    上传主图会静默失败（这正是实测踩到的坑）。
    """
    out = _read_catalog_csv()
    if not out and auto_fetch:
        if log:
            log("没有本地抖店目录快照，正在登录抖店抓取一次（可能要扫码，最多几分钟）…")
        if progress:
            progress(2, "抓取抖店目录…")
        refresh_catalog(progress=progress, log=log)
        out = _read_catalog_csv()
    return out


def shim_status() -> tuple[bool, str]:
    """检查附件上传和 AI 生成实际使用的 dws。"""
    p = _shim_binary()
    if p:
        return True, p
    return False, "缺少支持附件上传和 AI 字段的 dws。请运行 dws upgrade，或恢复 bin\\dws.exe。"


def refresh_catalog(progress=None, log=None) -> int:
    """重新抓一遍抖店目录（拿到最新主图/货号）。"""
    from .catalog import scrape_catalog
    try:
        recs = scrape_catalog(progress=progress, log=log)
        return len(recs)
    except Exception as exc:  # noqa: BLE001
        if log:
            log(f"抓取抖店目录失败：{exc}")
        return -1


def download_pic(kuanhao: str, url: str) -> Path | None:
    """下载抖店主图到本地缓存（按款号），返回本地路径。"""
    if not url:
        return None
    cache = work_dir() / "material_pics"
    cache.mkdir(parents=True, exist_ok=True)
    out = cache / f"{kuanhao}.jpg"
    if out.is_file() and out.stat().st_size > 0:
        return out
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            blob = resp.read()
        if len(blob) < 1024:
            return None
        tmp = tempfile.NamedTemporaryFile(dir=cache, suffix=".tmp", delete=False)
        staged = Path(tmp.name)
        try:
            with tmp:
                tmp.write(blob)
            staged.replace(out)
        finally:
            staged.unlink(missing_ok=True)
        return out
    except Exception:
        return None


@lru_cache(maxsize=8)
def _supports_shortcuts(path: str, modified_ns: int) -> bool:
    # 用文件修改时间作为缓存键，升级后重新自检即可识别。
    result = subprocess.run([path, "aitable", "--help"], capture_output=True,
                            timeout=15, env=dws.clean_env(), creationflags=NO_WINDOW)
    return result.returncode == 0 and all(
        flag in result.stdout for flag in (b"+attachment-put", b"+field-run-ai"))


def _shim_binary() -> str | None:
    candidates = (dws_binary(), shutil.which("dws.cmd"), *bundled_dws_paths())
    for path in dict.fromkeys(str(p) for p in candidates if p):
        try:
            if _supports_shortcuts(path, Path(path).stat().st_mtime_ns):
                return path
        except (OSError, subprocess.TimeoutExpired):
            continue
    return None


def attach_pic(record_id: str, pic_path: Path) -> bool:
    """把本地图片上传到该记录的「图片」字段（+attachment-put）。"""
    shim = _shim_binary()
    if not shim:
        return False
    cmd = [shim, "aitable", "+attachment-put",
           "--base-id", BASE_ID, "--table-id", MAIN_TABLE_ID,
           "--record-id", record_id, "--field-id", MAIN_FIELD["图片"],
           "--file", str(pic_path), "--mode", "replace",
           "--yes", "--format", "json"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=300,
                           creationflags=NO_WINDOW)
        return r.returncode == 0
    except Exception:
        return False


def run_ai(record_ids: list[str]) -> bool:
    """对指定记录跑 AI 生成（标题/正文/话题三个 AI 字段）。"""
    if not record_ids:
        return False
    shim = _shim_binary()
    if not shim:
        return False
    fields = f"{MAIN_FIELD['标题']},{MAIN_FIELD['正文']},{MAIN_FIELD['话题']}"
    cmd = [shim, "aitable", "+field-run-ai",
           "--base-id", BASE_ID, "--table-id", MAIN_TABLE_ID,
           "--field-ids", fields,
           "--record-ids", ",".join(record_ids[:500]),
           "--yes", "--format", "json"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=1800,
                           creationflags=NO_WINDOW)
        return r.returncode == 0
    except Exception:
        return False
