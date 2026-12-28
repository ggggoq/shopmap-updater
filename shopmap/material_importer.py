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
import hashlib
import io
import sqlite3
import time
from contextlib import closing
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
from . import media_probe
from . import owned_process
from . import runlog
from .settings import (
    BASE_ID, MAIN_FIELD, MAIN_TABLE_ID, NO_WINDOW,
    bundled_dws_paths, dws_binary, ffmpeg_exe, work_dir,
)

# 款号：1~3 字母 + 6~9 数字
KH_RE = re.compile(r"^([A-Z]{1,3}\d{6,9})")
# 文件名里的序号：KF95497432 (2).mp4 → 2
SEQ_RE = re.compile(r"\((\d+)\)\s*$")

VIDEO_EXTS = (".mp4", ".mov", ".m4v")

# 钉钉表格 AI 字段在「图片」列为空或损坏时自动生成的报错占位文本。
INVALID_AI_TEXT_MARKERS = (
    "请你提供有效的图片",
    "请提供有效的图片",
    "以便我为您进行图片理解",
    "无法识别图片",
    "未检测到有效图片",
)


def is_invalid_ai_text(text: str | None) -> bool:
    s = (text or "").strip()
    return bool(s) and any(marker in s for marker in INVALID_AI_TEXT_MARKERS)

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
    media_issues: list[str] = field(default_factory=list)
    duplicate_with: list[str] = field(default_factory=list)
    duration_s: float | None = None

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


def resolve_goods(items: list[VideoItem], progress=None, refresh: bool = False,
                  *, refresh_min_age_sec: float = 15.0) -> dict:
    """按款号查「商品对应表」，返回 {款号: {ok, entry, reason}}。

    progress(i, n, 款号)：每查完一个款号回调一次。这一步要读对照表、可能要联网，
    是最慢的一段，界面必须能显示「第几个 / 共几个」，否则看着像卡死。
    refresh=True 时在查表前统一强刷一次全表（默认 15s 内已有新鲜快照则直接复用），
    避免刚完成第 2 步更新或连扫多日目录时重复全表拉取，超窗仍强刷且失败绝不降级旧缓存。
    """
    res: dict[str, dict] = {}
    khs = sorted({i.kuanhao for i in items if i.kuanhao})
    if refresh and khs:
        from .lifecycle import checkpoint
        checkpoint()
        pmc.load_map(refresh=True, min_age_sec=refresh_min_age_sec)
    for i, kh in enumerate(khs, 1):
        from .lifecycle import checkpoint
        checkpoint()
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


def audit_scan_items(items: list[VideoItem], *, max_workers: int = 4,
                     timeout: float = 8.0, cancel_check=None) -> dict:
    """对扫描到的视频做并发只读体检（淘宝光合硬规格 + 同批重复视频），回填至 VideoItem 并返回结构化汇总。

    全程严格只读，任意文件不可达/ffmpeg缺失/超时均安全降级不抛异常。
    """
    report = media_probe.audit_videos(
        [it.path for it in items],
        max_workers=max_workers,
        timeout=timeout,
        cancel_check=cancel_check,
    )
    infos = report.get("infos") or {}
    tmall_issues = report.get("tmall_issues") or {}
    dup_groups = report.get("duplicate_groups") or []

    dup_peers: dict[str, list[str]] = {}
    for grp in dup_groups:
        name_counts: dict[str, int] = {}
        for p in grp:
            name_counts[p.name] = name_counts.get(p.name, 0) + 1
        for p in grp:
            key = path_key(p)
            others: list[str] = []
            for other in grp:
                if path_key(other) == key:
                    continue
                if name_counts.get(other.name, 0) > 1:
                    others.append(str(other))
                else:
                    others.append(other.name)
            dup_peers[key] = others

    for it in items:
        key = str(it.path)
        info = infos.get(key)
        it.duration_s = info.duration_s if info is not None else None
        it.media_issues = list(tmall_issues.get(key) or [])
        it.duplicate_with = list(dup_peers.get(path_key(it.path)) or [])

    return {
        "media_warnings": list(report.get("media_warnings") or []),
        "duplicate_groups": list(dup_groups),
    }


def path_key(path) -> str:
    return str(path or "").strip().replace("/", "\\").rstrip("\\").lower()


def existing_paths() -> dict:
    """主表里已有的「视频绝对路径」→ recordId（用于重复导入保护）。"""
    out: dict[str, str] = {}
    for row in dws.read_table_rows(MAIN_TABLE_ID, field_ids=[MAIN_FIELD["视频路径"]]):
        cells = row.get("cells") or {}
        v = dws.cell_to_text(cells.get(MAIN_FIELD["视频路径"])).strip()
        if v:
            key = path_key(v)
            rid = row.get("recordId") or ""
            # 空值标记歧义，只拦截本次选中的路径。
            out[key] = rid if out.get(key, rid) == rid else ""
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
    if dry_run or not items:
        return _import_items(items, dry_run, None)
    with closing(sqlite3.connect(work_dir() / "import_pending.sqlite3")) as db:
        db.execute("CREATE TABLE IF NOT EXISTS pending (base TEXT, tbl TEXT, path TEXT, "
                   "PRIMARY KEY (base, tbl, path))")
        return _import_items(items, False, db)


def _import_items(items, dry_run, db):
    from .lifecycle import checkpoint, stopping
    checkpoint()
    # 另一实例在读取路径后提交过导入时，不用旧快照继续建行。
    version = db.execute("PRAGMA data_version").fetchone() if db is not None else None
    scope = (BASE_ID, MAIN_TABLE_ID)
    dup = existing_paths()
    plan, updates = [], []
    selected = set()
    for it in items:
        key = path_key(it.abs_path)
        if key in selected:
            raise dws.DwsError(f"本批次重复选择了同一个视频：{it.abs_path}")
        selected.add(key)
        if key in dup:
            if not dup[key]:
                raise dws.DwsError(f"主表中该路径没有唯一行号，请先核对：{it.abs_path}")
            updates.append((dup[key], it))
        else:
            plan.append(it)

    created = 0
    new_ids: list[str] = []
    new_aligned: list[str] = []
    rid_by_path = {it.abs_path: rid for rid, it in updates if rid}
    if not dry_run:
        if plan:
            pending = {r[0] for r in db.execute("SELECT path FROM pending WHERE base=? AND tbl=?", scope)}
            for it in plan:
                if path_key(it.abs_path) in pending:
                    raise dws.DwsError(f"上次建行结果仍待核对，未重复提交：{it.abs_path}")
            created_ids: list[str] = []
            for start in range(0, len(plan), dws.WRITE_CHUNK):
                if stopping() and created:
                    # 已提交部分仍走下面的独立读回及 pending 清理，再退出。
                    plan = plan[:created]
                    break
                checkpoint()
                group = plan[start:start + dws.WRITE_CHUNK]
                rows = [{"cells": _cells_with_note(it)} for it in group]
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if version != db.execute("PRAGMA data_version").fetchone():
                        raise dws.DwsError("另一窗口正在导入，请等待完成后再核对")
                    db.executemany("INSERT INTO pending VALUES (?,?,?)",
                                   [(*scope, path_key(it.abs_path)) for it in group])
                try:
                    res = dws.write_rows(rows, MAIN_TABLE_ID, allow_write=True)
                    if isinstance(res, dict) and isinstance(res.get("created_ids"), list):
                        created_ids.extend(str(x) for x in res["created_ids"] if x)
                except dws.DwsNetworkError:
                    # 写回执丢失不代表没建行：按只读核对本组是否其实已落库，已落库则平滑恢复，绝不重放 create。
                    confirmed = False
                    for delay in (1.0, 2.5, 5.0):
                        time.sleep(delay)
                        try:
                            path2rid = existing_paths()
                        except dws.DwsError:
                            break
                        if all(path2rid.get(path_key(it.abs_path), "") for it in group):
                            confirmed = True
                            break
                    if not confirmed:
                        raise
                created += len(group)
            # 优先用 create 返回的 recordId 精准读回（免翻全表）；拿不到或不齐再回退全表扫描。
            if len(created_ids) == len(plan) and len(set(created_ids)) == len(created_ids):
                try:
                    by_id_paths: dict[str, str] = {}
                    for delay in (0, 1.0, 2.5):
                        if delay:
                            time.sleep(delay)
                        by_id_paths.clear()
                        for record in dws.read_records(created_ids, [MAIN_FIELD["视频路径"]], table_id=MAIN_TABLE_ID):
                            cells = record.get("cells") or {}
                            v = dws.cell_to_text(cells.get(MAIN_FIELD["视频路径"])).strip()
                            rid = record.get("recordId") or ""
                            if v and rid:
                                k = path_key(v)
                                by_id_paths[k] = rid if by_id_paths.get(k, rid) == rid else ""
                        cand = [by_id_paths.get(path_key(it.abs_path), "") for it in plan]
                        if all(cand):
                            new_aligned = cand
                            break
                except dws.DwsError:
                    new_aligned = []
            # 正常情况只读一次；延迟时只重复查询，绝不重放 create。
            if not (new_aligned and all(new_aligned)):
                for delay in (0, 1.0, 2.5, 5.0):
                    if delay:
                        time.sleep(delay)
                    path2rid = existing_paths()
                    new_aligned = [path2rid.get(path_key(it.abs_path), "") for it in plan]
                    if all(new_aligned):
                        break
                else:
                    missing = [it.abs_path for it, rid in zip(plan, new_aligned) if not rid]
                    raise dws.DwsError(f"已提交建行，仍有 {len(missing)} 个视频未读到唯一行号。"
                                       f"可稍后用同一素材核对，不会重新建行。首个路径：{missing[0]}")
            new_ids = list(new_aligned)
            rid_by_path.update((it.abs_path, rid) for it, rid in zip(plan, new_aligned))
        if items:
            with db:
                db.executemany("DELETE FROM pending WHERE base=? AND tbl=? AND path=?",
                               [(*scope, key) for key in selected])
        # 一次命令只更新不同记录；若输入两次命中同一行，仍按原顺序分别提交。
        checkpoint()
        batch = []
        seen = set()
        for rid, it in updates:
            if batch and (len(batch) >= dws.WRITE_CHUNK or rid in seen or not rid):
                checkpoint()
                dws.update_main_rows(batch)
                batch.clear()
                seen.clear()
            batch.append({"recordId": rid, "cells": _cells_with_note(it)})
            seen.add(rid)
        if batch:
            checkpoint()
            dws.update_main_rows(batch)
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
        pmc.invalidate_sales_cache()
        return len(recs)
    except Exception as exc:  # noqa: BLE001
        if log:
            log(f"抓取抖店目录失败：{exc}")
        return -1


def _valid_image_bytes(blob: bytes) -> bool:
    if not blob or len(blob) < 512:
        return False
    try:
        from PIL import Image
        with Image.open(io.BytesIO(blob)) as im:
            im.verify()
        return True
    except ImportError:
        return (blob.startswith(b"\xff\xd8\xff")
                or blob.startswith(b"\x89PNG\r\n\x1a\n")
                or (blob[:4] == b"RIFF" and blob[8:12] == b"WEBP"))
    except Exception:
        return False


def _valid_image_file(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 512:
            return False
        from PIL import Image
        with Image.open(path) as im:
            im.verify()
        return True
    except ImportError:
        try:
            return _valid_image_bytes(path.read_bytes()[:32] + b"\0" * 512)
        except OSError:
            return False
    except Exception:
        return False


def _save_as_jpeg(blob: bytes, out: Path) -> Path | None:
    """校验二进制确为图片并以标准 RGB JPEG 原子写入，防止 HTML 错误页或异常格式写入钉钉。"""
    if not _valid_image_bytes(blob):
        return None
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = blob
    try:
        from PIL import Image
        with Image.open(io.BytesIO(blob)) as im:
            if im.format != "JPEG" or im.mode != "RGB":
                buf = io.BytesIO()
                im.convert("RGB").save(buf, format="JPEG", quality=92)
                payload = buf.getvalue()
    except ImportError:
        pass
    except Exception:
        return None
    tmp = tempfile.NamedTemporaryFile(dir=out.parent, prefix=".pic_", suffix=".tmp", delete=False)
    staged = Path(tmp.name)
    try:
        with tmp:
            tmp.write(payload)
        staged.replace(out)
    finally:
        staged.unlink(missing_ok=True)
    return out if _valid_image_file(out) else None


def _cached_local_pic(kuanhao: str) -> Path | None:
    kh = (kuanhao or "").strip().upper()
    if not kh:
        return None
    base = work_dir()
    for sub in ("material_pics", "xhc_pics", "pics"):
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            p = base / sub / f"{kh}{ext}"
            if _valid_image_file(p):
                return p
    return None


def _download_bytes(url: str, *, timeout: int = 60) -> bytes:
    """优先直连国内图床（避开损坏的系统代理），失败后再回退系统默认代理。"""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    openers = (
        urllib.request.build_opener(urllib.request.ProxyHandler({})),
        urllib.request.build_opener(),
    )
    last_exc: Exception | None = None
    for opener in openers:
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def download_pic(kuanhao: str, url: str, *, log=None) -> Path | None:
    """下载抖店主图到本地缓存（按款号），返回已校验的本地图片路径。"""
    kh = (kuanhao or "").strip().upper()
    cached = _cached_local_pic(kh)
    if cached is not None:
        return cached
    if not url:
        return None
    cache = work_dir() / "material_pics"
    cache.mkdir(parents=True, exist_ok=True)
    name = kh or hashlib.sha1(url.encode("utf-8", errors="ignore")).hexdigest()[:12]
    out = cache / f"{name}.jpg"
    try:
        blob = _download_bytes(url, timeout=60)
        saved = _save_as_jpeg(blob, out)
        if saved is None:
            msg = f"款号 {kh or '-'} 主图下载内容不是有效图片（{len(blob)} 字节）"
            runlog.record("图片下载", msg, level="WARN")
            if log:
                log(msg)
            return None
        return saved
    except Exception as exc:  # noqa: BLE001
        msg = f"款号 {kh or '-'} 抖店主图下载失败：{type(exc).__name__}: {exc}"
        runlog.record("图片下载", msg, level="WARN")
        if log:
            log(msg)
        return None


def _frame_luma(path: Path) -> float:
    """粗估帧平均亮度（0~255），尽量避开片头纯黑帧。"""
    try:
        from PIL import Image
        with Image.open(path) as im:
            raw = im.convert("L").resize((32, 32)).tobytes()
            return sum(raw) / max(1, len(raw))
    except Exception:
        return 128.0


def extract_video_frame(video_path: str | Path | None, kuanhao: str = "", *, log=None) -> Path | None:
    """用内置 ffmpeg 从视频中提取一张有效 JPEG 帧，作为缺少抖店主图时的兜底图片。"""
    if not video_path:
        return None
    vpath = Path(str(video_path).strip())
    if not vpath.is_file():
        msg = f"视频文件不可达，无法提取图片：{vpath}"
        runlog.record("视频抽帧", msg, level="WARN")
        if log:
            log(msg)
        return None
    ff = ffmpeg_exe()
    if not ff.is_file():
        msg = f"缺少 ffmpeg（{ff}），无法从视频提取图片"
        runlog.record("视频抽帧", msg, level="WARN")
        if log:
            log(msg)
        return None
    try:
        st = vpath.stat()
        sig = f"{path_key(vpath)}|{st.st_size}|{st.st_mtime_ns}"
    except OSError as exc:
        msg = f"读取视频属性失败（{vpath}）：{exc}"
        runlog.record("视频抽帧", msg, level="WARN")
        if log:
            log(msg)
        return None

    kh = re.sub(r"[^A-Za-z0-9_-]", "", (kuanhao or "").strip().upper())
    digest = hashlib.sha1(sig.encode("utf-8", errors="ignore")).hexdigest()[:12]
    cache = work_dir() / "video_frames"
    cache.mkdir(parents=True, exist_ok=True)
    out = cache / f"{kh + '_' if kh else ''}{digest}.jpg"
    if _valid_image_file(out):
        return out

    best_blob: bytes | None = None
    best_luma = -1.0
    last_err = ""
    for seek in ("1.0", "0.2", "0"):
        tmp = tempfile.NamedTemporaryFile(dir=cache, prefix=".frame_", suffix=".jpg", delete=False)
        staged = Path(tmp.name)
        tmp.close()
        try:
            cmd = [
                str(ff), "-hide_banner", "-loglevel", "error", "-y",
                "-ss", seek, "-i", str(vpath),
                "-frames:v", "1", "-q:v", "2", str(staged),
            ]
            proc = owned_process.run(
                cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30, creationflags=NO_WINDOW,
            )
            if proc.returncode == 0 and _valid_image_file(staged):
                luma = _frame_luma(staged)
                blob = staged.read_bytes()
                if luma > best_luma:
                    best_luma = luma
                    best_blob = blob
                if luma >= 15.0:
                    break
            else:
                err_txt = (proc.stderr or proc.stdout or "").strip()
                last_err = err_txt[-240:] if err_txt else f"退出码 {proc.returncode}"
        except Exception as exc:  # noqa: BLE001
            last_err = f"{type(exc).__name__}: {exc}"
        finally:
            staged.unlink(missing_ok=True)

    if best_blob is not None:
        saved = _save_as_jpeg(best_blob, out)
        if saved is not None:
            runlog.record("视频抽帧", f"已从视频提取图片：{vpath.name} -> {saved.name}")
            return saved
    msg = f"视频提取图片失败（{vpath.name}）：{last_err or '未生成有效图像'}"
    runlog.record("视频抽帧", msg, level="WARN")
    if log:
        log(msg)
    return None


def resolve_pic(kuanhao: str, *, catalog_url: str = "", video_path: str | Path | None = None,
                log=None) -> tuple[Path | None, str]:
    """统一获取上传主图：本地缓存 → 抖店主图下载 → 视频抽帧兜底。"""
    kh = (kuanhao or "").strip().upper()
    cached = _cached_local_pic(kh)
    if cached is not None:
        return cached, "缓存主图"
    if catalog_url:
        downloaded = download_pic(kh, catalog_url, log=log)
        if downloaded is not None:
            return downloaded, "抖店主图"
    if video_path:
        frame = extract_video_frame(video_path, kh, log=log)
        if frame is not None:
            return frame, "视频截帧"
    return None, ""


@lru_cache(maxsize=8)
def _supports_shortcuts(path: str, modified_ns: int) -> bool:
    # 用文件修改时间作为缓存键，升级后重新自检即可识别。
    del modified_ns
    result = subprocess.run(
        [path, "aitable", "--help"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=15,
        env=dws.clean_env(),
        creationflags=NO_WINDOW,
    )
    return result.returncode == 0 and all(
        flag in result.stdout for flag in (b"+attachment-put", b"+field-run-ai"))


def _shim_binary() -> str | None:
    # 优先用独立原生 dws.exe（如项目 bin\dws.exe v1.0.71），最后才回退依赖会话环境变量的 dws.cmd。
    candidates = (dws_binary(), *bundled_dws_paths(), shutil.which("dws.cmd"))
    for path in dict.fromkeys(str(p) for p in candidates if p):
        try:
            if _supports_shortcuts(path, Path(path).stat().st_mtime_ns):
                return path
        except (OSError, subprocess.TimeoutExpired):
            continue
    return None


def _receipt_layers(payload, *, wrappers, statuses):
    """只展开协议封装（不把 plan / knownSideEffects 等解释为成功证据）。"""
    pending = [payload]
    layers = []
    while pending:
        layer = pending.pop()
        if not isinstance(layer, dict) or len(layers) >= 8:
            return []
        if (layer.get("status", "success") not in statuses or layer.get("error")
                or any(layer.get(k, True) is not True for k in ("success", "ok", "executed"))
                or any(layer.get(k, 0) != 0 for k in (
                    "failedCount", "unconfirmedCount", "conflictCount", "unknownCount", "errorCount"))):
            return []
        layers.append(layer)
        pending.extend(layer[k] for k in wrappers if k in layer)
    return layers


def _attachment_receipt_ok(payload, *, record_id: str, field_id: str) -> tuple[bool, str]:
    """按 +attachment-put 回执协议判定确认态；空、非 JSON、未执行或未确认一律拒绝。"""
    confirmed = False
    for layer in _receipt_layers(payload, wrappers=("data",), statuses=("ok", "success", "recovered", "verified")):
        if layer.get("operation", "attachment_put") != "attachment_put":
            return False, "回执不是附件上传结果"
        verification = layer.get("verification", {})
        if (not isinstance(verification, dict)
                or verification.get("status", "verified") != "verified"
                or verification.get("readback", "verified") != "verified"
                or verification.get("verified", True) is not True
                or layer.get("verified", True) is not True
                or layer.get("attachmentVerification", "verified") != "verified"):
            return False, "附件读回核验未通过"
        resolved = layer.get("resolved", {})
        if not isinstance(resolved, dict) or any(
            resolved.get(key, value) != value for key, value in
            (("recordId", record_id), ("fieldId", field_id), ("baseId", BASE_ID), ("tableId", MAIN_TABLE_ID))
        ):
            return False, "附件回执目标与请求不一致"
        if (resolved.get("recordId") == record_id and resolved.get("fieldId") == field_id
                and (verification.get("status") == "verified" or layer.get("attachmentVerification") == "verified")):
            confirmed = True
    return (True, "") if confirmed else (False, "未取得目标记录和字段的附件读回确认")


def _ai_receipt_ok(payload, *, expected_field_ids: list[str]) -> tuple[bool, str]:
    """按 +field-run-ai / field run-ai 契约判定「已受理」，不把空/未知/部分成功/冲突当成功。"""
    expected = set(expected_field_ids)
    task_lists = []
    for layer in _receipt_layers(payload, wrappers=("data", "receipt"), statuses=("success", "ok", "submitted")):
        if "fieldIds" in layer:
            ids = layer["fieldIds"]
            if (not isinstance(ids, list) or not all(isinstance(i, str) for i in ids)
                    or len(ids) != len(expected) or set(ids) != expected):
                return False, "AI 回执目标字段与请求不符"
        task_lists.extend(layer[k] for k in ("tasks", "results", "items", "fields") if k in layer)
    if len(task_lists) != 1 or not isinstance(task_lists[0], list):
        return False, "缺少唯一、有效的逐字段 AI 任务列表"
    remaining = expected.copy()
    for item in task_lists[0]:
        if not isinstance(item, dict) or item.get("status") != "submitted" or item.get("error"):
            return False, "AI 字段未确认受理"
        field = item.get("fieldId")
        task = item.get("taskId")
        if not isinstance(field, str) or field not in remaining:
            return False, "AI 字段缺失、重复或与请求不符"
        if not isinstance(task, str) or not task.strip():
            return False, "AI 字段缺少有效任务号"
        remaining.remove(field)
    if remaining or not expected:
        return False, "AI 逐字段任务未覆盖所请求字段"
    return True, ""


def _record_has_attachment(record_id: str, field_id: str) -> bool | None:
    """只读核查指定记录的附件字段是否已有值；返回 True/False，读回本身失败返回 None。"""
    for delay in (0.0, 1.0):
        if delay:
            time.sleep(delay)
        try:
            records = dws.read_records([record_id], [field_id], table_id=MAIN_TABLE_ID)
        except Exception:  # noqa: BLE001
            continue
        for rec in records:
            if rec.get("recordId") == record_id:
                val = (rec.get("cells") or {}).get(field_id)
                return bool(val)
        return False
    return None


def attach_pic(record_id: str, pic_path: Path) -> bool:
    """把本地图片上传到该记录的「图片」字段（+attachment-put）。"""
    pic = Path(pic_path)
    if pic.is_file():
        try:
            if pic.stat().st_size <= 0:
                runlog.record("上传主图", f"拒绝上传空图片文件：recordId={record_id} path={pic}", level="WARN")
                return False
            head = pic.read_bytes()[:32].lstrip().lower()
            if head.startswith((b"<html", b"<!doctype", b"<?xml")):
                runlog.record("上传主图", f"拒绝上传网页错误内容作为图片：recordId={record_id} path={pic}", level="WARN")
                return False
        except OSError as exc:
            runlog.record("上传主图", f"无法读取待上传图片：recordId={record_id} err={exc}", level="WARN")
            return False
    shim = _shim_binary()
    if not shim:
        runlog.record("上传主图", f"缺少支持附件上传的 dws：recordId={record_id}", level="WARN")
        return False
    field_id = MAIN_FIELD["图片"]
    args = ["aitable", "+attachment-put",
            "--base-id", BASE_ID, "--table-id", MAIN_TABLE_ID,
            "--record-id", record_id, "--field-id", field_id,
            "--file", str(pic), "--mode", "replace",
            "--yes", "--format", "json"]
    args.extend(dws.cli_network_args(shim, args, http_timeout=60))
    cmd = [shim, *args]
    validator = lambda p: _attachment_receipt_ok(p, record_id=record_id, field_id=field_id)
    ok, network_err = _media_command_detail(
        cmd, 120, "上传主图", f"记录：{record_id}", validator=validator, report_error=False,
    )
    if not ok and network_err:
        # 写入超时/断线不代表没上传成功：先只读核查该行图片列，若确实仍为空且为 replace 模式，再安全补传 1 次。
        has_pic = _record_has_attachment(record_id, field_id)
        if has_pic is True:
            runlog.record("上传主图", f"recordId={record_id} 回执超时但只读核查确认图片已落盘", level="INFO")
            ok = True
        elif has_pic is False:
            runlog.record("上传主图", f"recordId={record_id} 首次上传超时且核查仍为空，执行 1 次安全补传", level="WARN")
            time.sleep(1.5)
            ok, _ = _media_command_detail(
                cmd, 120, "上传主图", f"记录：{record_id}（核查为空后补传）",
                validator=validator, report_error=True,
            )
        else:
            from . import diag
            diag.report_hint("上传主图", network_err)
    elif not ok and network_err is None:
        pass
    runlog.record("上传主图", f"recordId={record_id} file={pic.name} -> {'成功' if ok else '未确认'}",
                  level="INFO" if ok else "WARN")
    return ok


def run_ai(record_ids: list[str]) -> bool:
    """对指定记录提交 AI 生成任务（标题/正文/话题三个 AI 字段；仅代表受理，不代表已完成）。"""
    if not record_ids:
        return False
    shim = _shim_binary()
    if not shim:
        return False
    field_ids = [MAIN_FIELD["标题"], MAIN_FIELD["正文"], MAIN_FIELD["话题"]]
    args = ["aitable", "+field-run-ai",
            "--base-id", BASE_ID, "--table-id", MAIN_TABLE_ID,
            "--field-ids", ",".join(field_ids),
            "--record-ids", ",".join(record_ids[:500]),
            "--yes", "--format", "json"]
    args.extend(dws.cli_network_args(shim, args, http_timeout=120))
    return _media_command(
        [shim, *args], 240, "提交 AI 文案任务", f"本组记录数：{len(record_ids[:500])}",
        validator=lambda p: _ai_receipt_ok(p, expected_field_ids=field_ids),
    )


def _media_command(cmd, timeout, title, context, *, validator) -> bool:
    ok, _ = _media_command_detail(cmd, timeout, title, context, validator=validator, report_error=True)
    return ok


def _media_command_detail(cmd, timeout, title, context, *, validator, report_error: bool = True) -> tuple[bool, Exception | None]:
    from . import diag

    started = time.monotonic()
    max_attempts = 1 + len(dws.PRE_EXEC_RETRY_DELAYS)
    for attempt in range(1, max_attempts + 1):
        try:
            with dws.dws_session_lock(timeout=max(30.0, float(timeout))):
                proc = dws.run_process_tree(cmd, timeout=timeout, env=dws.clean_env())
            text = (proc.stdout or proc.stderr or "").strip()
            payload = dws.parse_json_payload(text)
            if proc.returncode == 0:
                ok, why = validator(payload)
                if ok:
                    return True, None
                # 进程返回 0 但回执无效/未确认：绝不误报成功，也绝不自动重放。
                exc: Exception = dws.DwsError(f"{title}未确认：{why}", payload)
                exc.request_diagnostic = (
                    f"dws media：{title}；尝试 {attempt}；耗时 {time.monotonic() - started:.1f} 秒；"
                    f"单次进程时限 {timeout} 秒；退出码 0（回执未确认）"
                )
                exc.batch_diagnostic = context
                diag.report_hint(title, exc)
                return False, None

            msg = dws.payload_error_message(payload) or proc.stderr or text
            reason = next((r for pattern, r in dws._CONNECTION_ERRORS if re.search(pattern, msg, re.I)), None)
            if attempt < max_attempts and dws.is_proven_pre_execution_failure(payload, reason):
                time.sleep(dws.PRE_EXEC_RETRY_DELAYS[attempt - 1])
                continue
            if reason:
                exc = dws.DwsNetworkError(f"{title}：{reason}。", payload)
            else:
                exc = dws.DwsError(f"{title}退出码 {proc.returncode}：{msg[:300]}", payload)
            exc.request_diagnostic = (
                f"dws media：{title}；尝试 {attempt}；耗时 {time.monotonic() - started:.1f} 秒；"
                f"单次进程时限 {timeout} 秒；退出码 {proc.returncode}"
            )
            exc.batch_diagnostic = context
            if isinstance(exc, dws.DwsNetworkError) and not report_error:
                return False, exc
            diag.report_hint(title, exc)
            return False, None
        except subprocess.TimeoutExpired:
            exc = dws.DwsNetworkError(f"{title}：钉钉命令在 {timeout} 秒内没有返回。")
            exc.request_diagnostic = (
                f"dws media：{title}；尝试 {attempt}；耗时 {time.monotonic() - started:.1f} 秒；"
                f"单次进程时限 {timeout} 秒；退出码 未返回"
            )
            exc.batch_diagnostic = context
            if not report_error:
                return False, exc
            diag.report_hint(title, exc)
            return False, None
        except Exception as exc:
            exc.batch_diagnostic = context
            diag.report_hint(title, exc)
            return False, None
    return False, None
