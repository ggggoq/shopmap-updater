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
import subprocess
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from . import dws_client as dws
from . import map_client as pmc
from .settings import BASE_ID, MAIN_FIELD, MAIN_TABLE_ID, NO_WINDOW, work_dir

# 款号：1~3 字母 + 6~9 数字
KH_RE = re.compile(r"^([A-Z]{1,3}\d{6,9})")
# 文件名里的序号：KF95497432 (2).mp4 → 2
SEQ_RE = re.compile(r"\((\d+)\)\s*$")

VIDEO_EXTS = (".mp4", ".mov", ".m4v")

# 三个平台的「失败原因」列 fieldId
FAIL_FIELDS = [
    MAIN_FIELD["光合失败原因"],
    MAIN_FIELD["抖音失败原因"],
    MAIN_FIELD["小红书失败原因"],
]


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


def resolve_goods(items: list[VideoItem]) -> dict:
    """给每个视频查「商品对应表」。返回 {款号: {ok, entry, reason}}"""
    res: dict[str, dict] = {}
    for kh in sorted({i.kuanhao for i in items if i.kuanhao}):
        res[kh] = pmc.lookup(kh)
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
    return cells


def import_items(items: list[VideoItem], *, dry_run: bool = True) -> dict:
    """把选中的视频写进主表（每个视频一行）。

    已存在相同「视频绝对路径」的行 → **更新**那一行（补商品ID/主图），不重复建行。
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
    if not dry_run:
        if plan:
            res = dws.write_rows([{"cells": _cells_with_note(it)} for it in plan],
                                 MAIN_TABLE_ID, allow_write=True)
            created = res.get("written", len(plan))
        # 不依赖 create 回执的 recordId 格式：按视频路径回读匹配，稳
        path2rid = existing_paths()
        # new_aligned 与 plan **一一对齐**（缺失的用空串占位），
        # 调用方要按位置配对，不能用过滤后的 new_ids 去 zip plan（会错位）。
        new_aligned = [path2rid.get(it.abs_path, "") for it in plan]
        new_ids = [r for r in new_aligned if r]
        for rid, it in updates:
            dws.write_cells(rid, _cells_with_note(it), MAIN_TABLE_ID, allow_write=True)
    return {"planned": len(plan), "updated": len(updates),
            "created": created, "dry_run": dry_run,
            "plan": plan, "updates": updates,
            "new_ids": new_ids, "new_aligned": new_aligned}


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
    """附件上传 / AI 生成需要 **dws shim**（dws.cmd）。

    AppData 里那个 v1.0.60 的 dws.exe 没有 +attachment-put / +field-run-ai 这两个
    shortcut，只有 shim 有。找不到 shim 时上面两步会**静默失败**，
    所以要能在界面上明确告诉用户去装最新版「千问办公」。
    """
    p = _shim_binary()
    if p:
        return True, p
    return False, ("找不到 dws.cmd（支持附件上传 / AI 生成的 shim 版）。"
                   "请安装最新版「千问办公」客户端，或把 dws.cmd 所在目录加入 PATH。")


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
        out.write_bytes(blob)
        return out
    except Exception:
        return None


def _shim_binary() -> str | None:
    """找 dws shim（dws.cmd）。

    附件上传（+attachment-put）和 AI 生成（+field-run-ai）这两个 shortcut
    **只有 shim 版有**（PATH 上的 dws.cmd → v1.0.69.2）；
    AppData 里那个 v1.0.60 的 dws.exe 没有。所以这两步走 shim。
    """
    import shutil
    return shutil.which("dws.cmd") or shutil.which("dws")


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
