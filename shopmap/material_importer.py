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
import ctypes
import hashlib
import io
import os
import sqlite3
import time
import uuid
from contextlib import closing
import re
import shutil
import subprocess
import tempfile
import threading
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


_ACTIVE_OWNERS_LOCK = threading.Lock()
_ACTIVE_IMPORT_OWNERS: set[str] = set()
_PENDING_STATE_UNKNOWN = "create_unknown"
_PENDING_STATE_ACK_UNVERIFIED = "acknowledged_unverified"


def _is_pid_alive(pid: int) -> bool:
    """跨平台判断进程是否存活（Windows 用 OpenProcess + GetExitCodeProcess == STILL_ACTIVE）。"""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = kernel32.GetLastError()
            return err == ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_owner_alive(owner_id: str, pid: int) -> bool:
    """判断 pending 锁持有者是否仍存活（兼容同进程多线程并发与跨进程多实例）。"""
    oid = str(owner_id or "").strip()
    p = int(pid or 0)
    if not oid and p <= 0:
        return False
    if p == os.getpid():
        with _ACTIVE_OWNERS_LOCK:
            return oid in _ACTIVE_IMPORT_OWNERS
    if p > 0:
        return _is_pid_alive(p)
    with _ACTIVE_OWNERS_LOCK:
        return oid in _ACTIVE_IMPORT_OWNERS


def _ensure_pending_schema(db: sqlite3.Connection) -> None:
    """创建并自动迁移 import_pending.sqlite3 的 pending 表（向后兼容旧 3/7 列结构）。"""
    db.execute(
        "CREATE TABLE IF NOT EXISTS pending ("
        "base TEXT, tbl TEXT, path TEXT, "
        "owner_id TEXT NOT NULL DEFAULT '', "
        "pid INTEGER NOT NULL DEFAULT 0, "
        "started_at REAL NOT NULL DEFAULT 0, "
        "updated_at REAL NOT NULL DEFAULT 0, "
        "state TEXT NOT NULL DEFAULT 'create_unknown', "
        "PRIMARY KEY (base, tbl, path))"
    )
    cols = {row[1] for row in db.execute("PRAGMA table_info(pending)").fetchall()}
    migrations = (
        ("owner_id", "TEXT NOT NULL DEFAULT ''"),
        ("pid", "INTEGER NOT NULL DEFAULT 0"),
        ("started_at", "REAL NOT NULL DEFAULT 0"),
        ("updated_at", "REAL NOT NULL DEFAULT 0"),
        ("state", "TEXT NOT NULL DEFAULT 'create_unknown'"),
    )
    for col, ddl in migrations:
        if col not in cols:
            db.execute(f"ALTER TABLE pending ADD COLUMN {col} {ddl}")


def _try_claim_pending_locks(
    db: sqlite3.Connection,
    scope: tuple[str, str],
    keys: list[str],
    owner_id: str,
    pid: int,
) -> tuple[list[str], dict[str, tuple[str, int, float, str]]]:
    """在单次 BEGIN IMMEDIATE 事务内原子抢占 pending 锁。

    返回 (claimed_keys, held_by_others_map)，
    其中 held_by_others_map[key] = (owner_id, pid, updated_at, state)。
    凡 state == 'acknowledged_unverified' 的记录绝不允许再次抢锁发起新建。
    """
    now = time.time()
    claimed: list[str] = []
    held_by_others: dict[str, tuple[str, int, float, str]] = {}
    unique_keys = list(dict.fromkeys(keys))
    if not unique_keys:
        return claimed, held_by_others
    with db:
        db.execute("BEGIN IMMEDIATE")
        placeholders = ",".join("?" for _ in unique_keys)
        existing = {
            r[0]: (str(r[1] or ""), int(r[2] or 0), float(r[3] or 0.0), str(r[4] or _PENDING_STATE_UNKNOWN))
            for r in db.execute(
                f"SELECT path, owner_id, pid, updated_at, state FROM pending "
                f"WHERE base=? AND tbl=? AND path IN ({placeholders})",
                (*scope, *unique_keys),
            ).fetchall()
        }
        to_insert = []
        to_touch = []
        for k in unique_keys:
            info = existing.get(k)
            if info is None:
                to_insert.append((*scope, k, owner_id, pid, now, now, _PENDING_STATE_UNKNOWN))
                claimed.append(k)
            elif info[3] == _PENDING_STATE_ACK_UNVERIFIED:
                held_by_others[k] = info
            elif info[0] == owner_id:
                to_touch.append((now, *scope, k, owner_id))
                claimed.append(k)
            else:
                held_by_others[k] = info
        if to_insert:
            db.executemany(
                "INSERT INTO pending(base, tbl, path, owner_id, pid, started_at, updated_at, state) "
                "VALUES (?,?,?,?,?,?,?,?)",
                to_insert,
            )
        if to_touch:
            db.executemany(
                "UPDATE pending SET updated_at=? WHERE base=? AND tbl=? AND path=? AND owner_id=?",
                to_touch,
            )
    return claimed, held_by_others


def _mark_pending_state(
    db: sqlite3.Connection,
    scope: tuple[str, str],
    keys: list[str] | set[str],
    owner_id: str,
    state: str,
) -> None:
    """持久化更新当前任务持有锁的 state（如 acknowledged_unverified），跨重启延续防重保护。"""
    unique_keys = list(dict.fromkeys(keys))
    if not unique_keys:
        return
    now = time.time()
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.executemany(
            "UPDATE pending SET state=?, updated_at=? "
            "WHERE base=? AND tbl=? AND path=? AND owner_id=?",
            [(state, now, *scope, k, owner_id) for k in unique_keys],
        )


def _release_pending_locks(
    db: sqlite3.Connection,
    scope: tuple[str, str],
    keys: list[str] | set[str],
    *,
    owner_id: str,
    allow_dead_takeover: bool = False,
    confirmed_in_table: bool = False,
) -> list[str]:
    """基于 owner_id CAS 条件的安全删锁（彻底消除无条件按路径越权删锁）：
    - 严禁删除任何仍在活跃运行中的其他 owner 的锁；
    - confirmed_in_table=True（主表已真实读回有效 recordId）：按原 owner_id CAS 仅清理自己或已死 owner 的锁；
    - confirmed_in_table=False（准备解锁补建）：仅允许删除 state='create_unknown' 且属自己或已死 owner（allow_dead_takeover=True）的锁，
      严禁解锁 state='acknowledged_unverified' 的锁！
    """
    unique_keys = list(dict.fromkeys(keys))
    if not unique_keys:
        return []
    deleted: list[str] = []
    with db:
        db.execute("BEGIN IMMEDIATE")
        placeholders = ",".join("?" for _ in unique_keys)
        rows = db.execute(
            f"SELECT path, owner_id, pid, state FROM pending "
            f"WHERE base=? AND tbl=? AND path IN ({placeholders})",
            (*scope, *unique_keys),
        ).fetchall()
        cas_confirmed: list[tuple[str, str, str, str]] = []
        cas_unlock: list[tuple[str, str, str, str, str]] = []
        for k, row_owner, row_pid, row_state in rows:
            ro = str(row_owner or "")
            rp = int(row_pid or 0)
            rs = str(row_state or _PENDING_STATE_UNKNOWN)
            if confirmed_in_table:
                if ro == owner_id or not _is_owner_alive(ro, rp):
                    cas_confirmed.append((*scope, k, ro))
                    deleted.append(k)
            else:
                if rs != _PENDING_STATE_UNKNOWN:
                    continue
                if ro == owner_id:
                    cas_unlock.append((*scope, k, ro, _PENDING_STATE_UNKNOWN))
                    deleted.append(k)
                elif allow_dead_takeover and not _is_owner_alive(ro, rp):
                    cas_unlock.append((*scope, k, ro, _PENDING_STATE_UNKNOWN))
                    deleted.append(k)
        if cas_confirmed:
            db.executemany(
                "DELETE FROM pending WHERE base=? AND tbl=? AND path=? AND owner_id=?",
                cas_confirmed,
            )
        if cas_unlock:
            db.executemany(
                "DELETE FROM pending WHERE base=? AND tbl=? AND path=? AND owner_id=? AND state=?",
                cas_unlock,
            )
    return deleted


def import_items(items: list[VideoItem], *, dry_run: bool = True) -> dict:
    """把选中的视频写进主表（每个视频一行）。

    已存在相同「视频绝对路径」的行 → **更新**那一行（补商品ID/主图），不重复建行。
    rid_by_path 只包含本次输入中已确定 recordId 的路径；预演时仅包含已有行。
    """
    if dry_run or not items:
        return _import_items(items, dry_run, None)
    with closing(sqlite3.connect(work_dir() / "import_pending.sqlite3", timeout=30.0)) as db:
        _ensure_pending_schema(db)
        return _import_items(items, False, db)


def _import_items(items, dry_run, db):
    from .lifecycle import checkpoint, stopping
    checkpoint()
    scope = (BASE_ID, MAIN_TABLE_ID)
    selected_list: list[str] = []
    selected: set[str] = set()
    for it in items:
        key = path_key(it.abs_path)
        if key in selected:
            raise dws.DwsError(f"本批次重复选择了同一个视频：{it.abs_path}")
        selected.add(key)
        selected_list.append(key)

    if dry_run or not items:
        dup = existing_paths()
        plan, updates = [], []
        for it in items:
            key = path_key(it.abs_path)
            if key in dup:
                if not dup[key]:
                    raise dws.DwsError(f"主表中该路径没有唯一行号，请先核对：{it.abs_path}")
                updates.append((dup[key], it))
            else:
                plan.append(it)
        rid_by_path = {it.abs_path: rid for rid, it in updates if rid}
        return {"planned": len(plan), "updated": len(updates),
                "created": 0, "dry_run": dry_run,
                "plan": plan, "updates": updates,
                "new_ids": [], "new_aligned": [], "rid_by_path": rid_by_path}

    owner_id = f"sync-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    with _ACTIVE_OWNERS_LOCK:
        _ACTIVE_IMPORT_OWNERS.add(owner_id)
    claimed_keys: list[str] = []
    submitted_keys: set[str] = set()
    try:
        # P1-C：先在单次 BEGIN IMMEDIATE 事务内原子抢锁，再做新鲜 existing_paths() 查表，
        # 既彻底封死「先读后抢锁」TOCTOU 竞态，又保持写前仅 1 次全表读。
        claimed_keys, held_by_others = _try_claim_pending_locks(
            db, scope, selected_list, owner_id, os.getpid(),
        )
        dup = existing_paths()
        plan, updates = [], []
        existing_in_table_keys: list[str] = []
        for it in items:
            key = path_key(it.abs_path)
            if key in dup:
                if not dup[key]:
                    raise dws.DwsError(f"主表中该路径没有唯一行号，请先核对：{it.abs_path}")
                updates.append((dup[key], it))
                existing_in_table_keys.append(key)
            else:
                if key in held_by_others:
                    raise dws.DwsError(f"上次建行结果仍待核对，未重复提交：{it.abs_path}")
                plan.append(it)

        if existing_in_table_keys:
            _release_pending_locks(
                db, scope, existing_in_table_keys, owner_id=owner_id, confirmed_in_table=True,
            )

        created = 0
        new_ids: list[str] = []
        new_aligned: list[str] = []
        rid_by_path = {it.abs_path: rid for rid, it in updates if rid}

        if plan:
            created_ids: list[str] = []
            for start in range(0, len(plan), dws.WRITE_CHUNK):
                if stopping() and created:
                    # 已提交部分仍走下面的独立读回及 pending 清理，再退出。
                    plan = plan[:created]
                    break
                checkpoint()
                group = plan[start:start + dws.WRITE_CHUNK]
                group_keys = [path_key(it.abs_path) for it in group]
                rows = [{"cells": _cells_with_note(it)} for it in group]
                submitted_keys.update(group_keys)
                try:
                    res = dws.write_rows(rows, MAIN_TABLE_ID, allow_write=True)
                    # P0-A：每批 write_rows 返回成功的下一行立即持久化 acknowledged_unverified，
                    # 确保即便随后读回失败/取消/后批异常，前批绝不会被重启误解锁重建！
                    _mark_pending_state(db, scope, group_keys, owner_id, _PENDING_STATE_ACK_UNVERIFIED)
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
                    _mark_pending_state(
                        db, scope, [path_key(p) for p in missing], owner_id, _PENDING_STATE_ACK_UNVERIFIED,
                    )
                    raise dws.DwsError(f"已提交建行，仍有 {len(missing)} 个视频未读到唯一行号。"
                                       f"可稍后用同一素材核对，不会重新建行。首个路径：{missing[0]}")
            new_ids = list(new_aligned)
            rid_by_path.update((it.abs_path, rid) for it, rid in zip(plan, new_aligned))
        if items:
            confirmed_keys = [path_key(it.abs_path) for it in plan] + existing_in_table_keys
            if confirmed_keys:
                _release_pending_locks(db, scope, confirmed_keys, owner_id=owner_id, confirmed_in_table=True)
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
    finally:
        # 仅释放尚未调用过 write_rows 的本任务自有锁；已进入 write_rows 的路径锁绝不误删
        unsubmitted = [k for k in claimed_keys if k not in submitted_keys]
        if unsubmitted:
            try:
                _release_pending_locks(db, scope, unsubmitted, owner_id=owner_id, confirmed_in_table=False)
            except Exception:
                pass
        with _ACTIVE_OWNERS_LOCK:
            _ACTIVE_IMPORT_OWNERS.discard(owner_id)


def _claim_created_ids(group: list[VideoItem], created_ids: list[str]) -> dict[str, str]:
    """优先用 create 返回的 recordId 精准窄读回认领；不齐时返回空 dict 交由全表对账处理。"""
    if len(created_ids) != len(group) or len(set(created_ids)) != len(created_ids):
        return {}
    by_key: dict[str, str] = {}
    for delay in (0.0, 1.0):
        if delay:
            time.sleep(delay)
        by_key.clear()
        records = dws.read_records(created_ids, [MAIN_FIELD["视频路径"]], table_id=MAIN_TABLE_ID)
        for record in records:
            cells = record.get("cells") or {}
            v = dws.cell_to_text(cells.get(MAIN_FIELD["视频路径"])).strip()
            rid = str(record.get("recordId") or "")
            if v and rid:
                k = path_key(v)
                by_key[k] = rid if by_key.get(k, rid) == rid else ""
        if all(by_key.get(path_key(it.abs_path), "") for it in group):
            return {it.abs_path: by_key[path_key(it.abs_path)] for it in group}
    return {}


def import_items_with_retry(
    items: list[VideoItem],
    *,
    dry_run: bool = False,
    cancel_event: threading.Event | None = None,
    global_stop: threading.Event | None = None,
    retry_now_event: threading.Event | None = None,
    on_status=None,
    create_cooldown_sec: float = 30.0,
    backoff_delays: tuple[float, ...] = (15, 30, 60, 120),
    progress=None,
) -> dict:
    """带断网自动监控、建行超时冷却对账解锁与降级小批补建的安全导入入口。

    与原 import_items() 共享同一套 import_pending.sqlite3 防重锁表，不破坏原接口契约：
    - 建行批次抛 DwsNetworkError 时绝不立即重放，先等待至少 create_cooldown_sec（默认 30s）；
    - 冷却后全表对账 existing_paths()：认领已落库单一有效 recordId 并删其 pending 锁；
    - 发现任意选中路径存在歧义重复（recordId == ""）立即抛出不可重试 DwsError 终止监控；
    - 冷却且全表读回确认仍不存在的路径，仅解除这些缺失路径的 pending 锁，降级为小批次（≤10 行）补建；
    - 已有行更新遇网络错退避后按行号核对，仅重放未对齐差集。
    """
    from .retry_monitor import MonitorStopped, RetryMonitor

    if dry_run or not items:
        return import_items(items, dry_run=dry_run)

    seen_keys: set[str] = set()
    for it in items:
        k = path_key(it.abs_path)
        if k in seen_keys:
            raise dws.DwsError(f"本批次重复选择了同一个视频：{it.abs_path}")
        seen_keys.add(k)

    scope = (BASE_ID, MAIN_TABLE_ID)
    total = len(items)
    monitor = RetryMonitor(
        "import",
        "素材导入写表",
        total_count=total,
        backoff_delays=backoff_delays,
        on_status=on_status,
        cancel_event=cancel_event,
        global_stop=global_stop,
        retry_now_event=retry_now_event,
    )

    def _report_progress(done: int, msg: str) -> None:
        if progress is not None:
            try:
                progress(done, total, msg)
            except Exception:
                pass

    def _read_existing_with_retry(*, phase_reason: str, done_count: int, retryable_count: int) -> dict[str, str]:
        while True:
            monitor.check_stopped()
            monitor.emit(
                "reconciling",
                done_count=done_count,
                retryable_count=retryable_count,
                reason=phase_reason,
                detail="正在对账钉钉主表已有路径…",
            )
            try:
                return existing_paths()
            except dws.DwsError as exc:
                if not dws.is_retryable_dws_error(exc):
                    monitor.emit("failed", done_count=done_count, retryable_count=0, reason=str(exc))
                    raise
                monitor.wait_next_round(
                    done_count=done_count,
                    retryable_count=retryable_count,
                    reason=f"对账主表断网，等待重试：{exc}",
                )

    def _reconcile_paths(
        db: sqlite3.Connection,
        dup: dict[str, str],
        rid_by_path: dict[str, str],
        *,
        unlock_missing_keys: set[str] | None = None,
        owner_id: str | None = None,
        allow_dead_takeover: bool = False,
    ) -> tuple[int, list[VideoItem]]:
        claimed = 0
        claimed_keys: list[str] = []
        missing_items: list[VideoItem] = []
        for it in items:
            k = path_key(it.abs_path)
            if k in dup:
                rid = dup[k]
                if not rid:
                    err = dws.DwsError(f"主表中该路径没有唯一行号，请先核对：{it.abs_path}")
                    monitor.emit("failed", done_count=len(rid_by_path), retryable_count=0, reason=str(err))
                    raise err
                if it.abs_path not in rid_by_path:
                    rid_by_path[it.abs_path] = rid
                    claimed += 1
                    claimed_keys.append(k)
                else:
                    rid_by_path[it.abs_path] = rid
                    claimed_keys.append(k)
            elif it.abs_path not in rid_by_path:
                missing_items.append(it)

        if claimed_keys:
            _release_pending_locks(
                db, scope, claimed_keys,
                owner_id=owner_id or "",
                confirmed_in_table=True,
            )
        if unlock_missing_keys:
            missing_key_set = {path_key(it.abs_path) for it in missing_items}
            unlock_targets = [k for k in unlock_missing_keys if k in missing_key_set]
            if unlock_targets:
                _release_pending_locks(
                    db,
                    scope,
                    unlock_targets,
                    owner_id=owner_id or "",
                    allow_dead_takeover=allow_dead_takeover,
                    confirmed_in_table=False,
                )
        return claimed, missing_items

    def _cooldown_reconcile(
        db: sqlite3.Connection,
        rid_by_path: dict[str, str],
        target_keys: set[str],
        *,
        cooldown_start: float,
        phase_reason: str,
        wait_reason: str,
        detail: str = "",
        unlock_on_confirmed_missing: bool = True,
        owner_id: str | None = None,
        allow_dead_takeover: bool = False,
        made_progress_initial: bool = False,
    ) -> list[VideoItem]:
        """硬冷却门禁对账：
        - 冷却截止时间 cooldown_deadline = cooldown_start + create_cooldown_sec；
        - 冷却期内点 retry_now 仅允许发起只读对账认领已落库项，绝不解锁 pending、绝不重放建行；
        - 仅当本次只读对账是在 read_started_at >= cooldown_deadline 之后发起并返回确认缺失时，
          才允许在 unlock_on_confirmed_missing=True 时执行解锁。
        """
        cooldown_deadline = cooldown_start + max(0.0, float(create_cooldown_sec))
        first_wait = True
        while True:
            monitor.check_stopped()
            rem = cooldown_deadline - time.monotonic()
            if rem > 0.0:
                monitor.wait_next_round(
                    min_delay=rem,
                    made_progress=made_progress_initial if first_wait else False,
                    done_count=len(rid_by_path),
                    retryable_count=sum(1 for it in items if it.abs_path not in rid_by_path),
                    reason=wait_reason,
                    detail=detail,
                )
                first_wait = False

            # 记录本次只读对账真正发起的时刻：只有 read_started_at >= cooldown_deadline 的新鲜读回
            # 才具备解锁缺失 pending 锁的资格，彻底阻断旧快照或 retry_now 提前解锁！
            read_started_at = time.monotonic()
            dup_after = _read_existing_with_retry(
                phase_reason=phase_reason,
                done_count=len(rid_by_path),
                retryable_count=sum(1 for it in items if it.abs_path not in rid_by_path),
            )
            fresh_after_deadline = read_started_at >= cooldown_deadline
            can_unlock = bool(unlock_on_confirmed_missing and fresh_after_deadline)
            claimed, still_missing = _reconcile_paths(
                db,
                dup_after,
                rid_by_path,
                unlock_missing_keys=target_keys if can_unlock else None,
                owner_id=owner_id,
                allow_dead_takeover=allow_dead_takeover,
            )
            if claimed:
                monitor.record_progress()
            target_missing = [it for it in still_missing if path_key(it.abs_path) in target_keys]
            if not target_missing:
                return []
            if fresh_after_deadline:
                return target_missing
            # 尚未跨越冷却截止时间（例如被 retry_now 提前唤醒）：继续等满冷却窗口后再做新鲜读回

    owner_id = f"imp-{os.getpid()}-{uuid.uuid4().hex[:10]}"
    pid = os.getpid()
    with _ACTIVE_OWNERS_LOCK:
        _ACTIVE_IMPORT_OWNERS.add(owner_id)
    try:
        with closing(sqlite3.connect(work_dir() / "import_pending.sqlite3", timeout=30.0)) as db:
            _ensure_pending_schema(db)
            monitor.round_no = 1
            rid_by_path: dict[str, str] = {}
            dup0 = _read_existing_with_retry(
                phase_reason="初始化核对主表路径", done_count=0, retryable_count=total,
            )
            _, initial_missing = _reconcile_paths(db, dup0, rid_by_path, owner_id=owner_id)
            original_plan_keys = [path_key(it.abs_path) for it in initial_missing]
            needs_update_keys = {path_key(it.abs_path) for it in items if it.abs_path in rid_by_path}

            # 路径 2：检查启动前已存在的 pending 锁，严格区分：
            # (a) state == 'acknowledged_unverified' → 跨进程/跨重启持续阻断，绝不解锁重建；
            # (b) 活跃并发任务持有 → 绝不抢锁；
            # (c) state == 'create_unknown' 且已死残留 → 硬冷却对账后才允许安全接管。
            existing_rows = {
                r[0]: (str(r[1] or ""), int(r[2] or 0), str(r[3] or _PENDING_STATE_UNKNOWN))
                for r in db.execute(
                    "SELECT path, owner_id, pid, state FROM pending WHERE base=? AND tbl=?", scope
                ).fetchall()
            }
            ack_unverified_initial = [
                it for it in initial_missing
                if (existing_rows.get(path_key(it.abs_path)) or ("", 0, ""))[2] == _PENDING_STATE_ACK_UNVERIFIED
            ]
            if ack_unverified_initial:
                err = dws.DwsError(
                    f"上次建行已收到成功回执但主表仍未查到 {len(ack_unverified_initial)} 条记录"
                    f"（acknowledged_unverified），已阻断重复建行，请人工核对钉钉主表。"
                    f"首个路径：{ack_unverified_initial[0].abs_path}"
                )
                monitor.emit("failed", done_count=len(rid_by_path), retryable_count=0, reason=str(err))
                raise err

            dead_stale_locked = {
                k for k in original_plan_keys
                if k in existing_rows
                and existing_rows[k][2] == _PENDING_STATE_UNKNOWN
                and not _is_owner_alive(existing_rows[k][0], existing_rows[k][1])
            }
            if dead_stale_locked:
                _cooldown_reconcile(
                    db,
                    rid_by_path,
                    dead_stale_locked,
                    cooldown_start=time.monotonic(),
                    phase_reason="冷却后核对历史残留建行记录",
                    wait_reason=f"检测到 {len(dead_stale_locked)} 条历史待核对建行记录，冷却核对后再补建",
                    unlock_on_confirmed_missing=True,
                    owner_id=owner_id,
                    allow_dead_takeover=True,
                    made_progress_initial=True,
                )

            chunk_size = max(1, int(dws.WRITE_CHUNK))

            # ---------------- 阶段 1：原子抢锁 + 二次对账 + 建行 + 硬冷却对账 + 降级小批补建 ----------------
            while True:
                monitor.check_stopped()
                missing_items = [it for it in items if it.abs_path not in rid_by_path]
                if not missing_items:
                    break
                monitor.emit(
                    "running",
                    done_count=len(rid_by_path),
                    retryable_count=len(missing_items),
                    reason=f"正在补建 {len(missing_items)} 条视频记录（每批 {chunk_size} 条）",
                )
                _report_progress(len(rid_by_path), f"正在写入主表（剩余 {len(missing_items)} 条）…")

                batch_failed = False
                for start in range(0, len(missing_items), chunk_size):
                    monitor.check_stopped()
                    group = missing_items[start:start + chunk_size]
                    group_keys_list = [path_key(it.abs_path) for it in group]

                    claimed_keys, held_by_others = _try_claim_pending_locks(
                        db, scope, group_keys_list, owner_id, pid,
                    )
                    if held_by_others:
                        ack_other_keys = {
                            k for k, (_ro, _rp, _ts, rstate) in held_by_others.items()
                            if rstate == _PENDING_STATE_ACK_UNVERIFIED
                        }
                        if ack_other_keys:
                            if claimed_keys:
                                _release_pending_locks(db, scope, claimed_keys, owner_id=owner_id)
                            sample_path = next(
                                (it.abs_path for it in group if path_key(it.abs_path) in ack_other_keys),
                                next(iter(ack_other_keys)),
                            )
                            err = dws.DwsError(
                                f"上次建行已收到成功回执但主表仍未查到记录（acknowledged_unverified），"
                                f"已阻断重复建行，请人工核对钉钉主表：{sample_path}"
                            )
                            monitor.emit("failed", done_count=len(rid_by_path), retryable_count=0, reason=str(err))
                            raise err

                        # 区分活跃其他任务 vs 已死残留：活跃持有绝对禁止抢锁和建行！
                        dead_other_keys = {
                            k for k, (ro, rp, _ts, rstate) in held_by_others.items()
                            if rstate == _PENDING_STATE_UNKNOWN and not _is_owner_alive(ro, rp)
                        }
                        alive_other_keys = set(held_by_others.keys()) - dead_other_keys
                        if alive_other_keys:
                            if claimed_keys:
                                _release_pending_locks(db, scope, claimed_keys, owner_id=owner_id)
                            monitor.round_no += 1
                            monitor.wait_next_round(
                                min_delay=min(0.2, max(0.01, float(backoff_delays[0]))),
                                made_progress=True,
                                done_count=len(rid_by_path),
                                retryable_count=len(missing_items),
                                reason=f"检测到 {len(alive_other_keys)} 条视频正由另一任务建行，等待对账不重复提交",
                            )
                            dup_peer = _read_existing_with_retry(
                                phase_reason="并发导入互斥只读对账",
                                done_count=len(rid_by_path),
                                retryable_count=len(missing_items),
                            )
                            claimed_n, _ = _reconcile_paths(db, dup_peer, rid_by_path, owner_id=owner_id)
                            if claimed_n:
                                monitor.record_progress()
                            batch_failed = True
                            break
                        if dead_other_keys:
                            if claimed_keys:
                                _release_pending_locks(db, scope, claimed_keys, owner_id=owner_id)
                            _cooldown_reconcile(
                                db,
                                rid_by_path,
                                dead_other_keys,
                                cooldown_start=time.monotonic(),
                                phase_reason="冷却后核对已退出任务的残留锁",
                                wait_reason=f"检测到 {len(dead_other_keys)} 条已退出任务残留锁，冷却核对后再接管",
                                unlock_on_confirmed_missing=True,
                                owner_id=owner_id,
                                allow_dead_takeover=True,
                                made_progress_initial=True,
                            )
                            batch_failed = True
                            break

                    # 抢锁后二次对账（封死先读后抢锁 TOCTOU 竞态）：
                    # 若另一并发任务刚建好行并释放锁，此处立即可见并认领，直接跳过 write_rows 零重复建行！
                    if claimed_keys:
                        dup_after_claim = _read_existing_with_retry(
                            phase_reason="抢锁后建行前二次核对主表",
                            done_count=len(rid_by_path),
                            retryable_count=len(missing_items),
                        )
                        claimed_now, _ = _reconcile_paths(
                            db, dup_after_claim, rid_by_path, owner_id=owner_id,
                        )
                        if claimed_now:
                            monitor.record_progress()
                        group = [it for it in group if it.abs_path not in rid_by_path]
                        if not group:
                            _report_progress(len(rid_by_path), f"已认领 {len(rid_by_path)}/{total}")
                            continue
                        group_keys_list = [path_key(it.abs_path) for it in group]

                    group_keys = set(group_keys_list)
                    rows = [{"cells": _cells_with_note(it)} for it in group]

                    try:
                        res = dws.write_rows(rows, MAIN_TABLE_ID, allow_write=True)
                        # P0-A：write_rows 返回成功的下一行立即持久化 acknowledged_unverified，
                        # 早于任何读回、等待或取消检查，彻底封死取消/读回异常后重启误解锁重建！
                        _mark_pending_state(db, scope, group_keys, owner_id, _PENDING_STATE_ACK_UNVERIFIED)
                    except dws.DwsError as exc:
                        if not dws.is_retryable_dws_error(exc):
                            monitor.emit(
                                "failed",
                                done_count=len(rid_by_path),
                                retryable_count=0,
                                reason=str(exc),
                            )
                            raise
                        timeout_at = time.monotonic()
                        chunk_size = max(1, min(10, int(dws.WRITE_CHUNK)))
                        monitor.round_no += 1
                        # 路径 1：建行超时严格走硬冷却门禁（read_started_at >= timeout_at + create_cooldown_sec）
                        _cooldown_reconcile(
                            db,
                            rid_by_path,
                            group_keys,
                            cooldown_start=timeout_at,
                            phase_reason="建行超时后全表对账",
                            wait_reason=f"建行未收到确认，冷却后全表对账：{exc}",
                            detail=f"待确认 {len(group)} 条，冷却完成后认领已落库项并按小批({chunk_size})补建缺失项",
                            unlock_on_confirmed_missing=True,
                            owner_id=owner_id,
                            allow_dead_takeover=False,
                        )
                        batch_failed = True
                        break

                    # 本批 create 成功返回：重置退避，尽量精准读回认领，失败则交由只读全表对账（绝不重放本批）
                    monitor.record_progress()
                    created_ids = [
                        str(x) for x in (res.get("created_ids") or []) if x
                    ] if isinstance(res, dict) else []
                    claimed_map: dict[str, str] = {}
                    if created_ids:
                        try:
                            claimed_map = _claim_created_ids(group, created_ids)
                        except dws.DwsError as exc:
                            if not dws.is_retryable_dws_error(exc):
                                raise
                            claimed_map = {}
                    if claimed_map and len(claimed_map) == len(group):
                        rid_by_path.update(claimed_map)
                        _release_pending_locks(
                            db, scope, group_keys, owner_id=owner_id, confirmed_in_table=True,
                        )
                        _report_progress(len(rid_by_path), f"已建行 {len(rid_by_path)}/{total}")
                    else:
                        # 路径 3：明确收到建行成功回执但读回滞后 —— 只读复核，绝不解锁盲目重建，持久化 acknowledged_unverified！
                        reconciled_batch = False
                        for delay in (0.0, 1.0, 2.5):
                            if delay:
                                monitor.check_stopped()
                                res_w = monitor.handle.wait_interruptible(delay, global_stop=global_stop)
                                if res_w == "stopped":
                                    raise MonitorStopped()
                            dup_ok = _read_existing_with_retry(
                                phase_reason="核对刚提交建行的记录",
                                done_count=len(rid_by_path),
                                retryable_count=len(group),
                            )
                            _reconcile_paths(db, dup_ok, rid_by_path, owner_id=owner_id)
                            if all(it.abs_path in rid_by_path for it in group):
                                reconciled_batch = True
                                break
                        if not reconciled_batch:
                            monitor.round_no += 1
                            still_unseen = _cooldown_reconcile(
                                db,
                                rid_by_path,
                                group_keys,
                                cooldown_start=time.monotonic(),
                                phase_reason="建行成功回执读回滞后复核",
                                wait_reason="建行已收到成功回执但读回滞后，冷却后只读复核（绝不重建）",
                                unlock_on_confirmed_missing=False,
                                owner_id=owner_id,
                                allow_dead_takeover=False,
                                made_progress_initial=True,
                            )
                            if still_unseen:
                                _mark_pending_state(
                                    db,
                                    scope,
                                    [path_key(it.abs_path) for it in still_unseen],
                                    owner_id,
                                    _PENDING_STATE_ACK_UNVERIFIED,
                                )
                                err = dws.DwsError(
                                    f"建行已收到成功回执，但冷却复核后仍有 {len(still_unseen)} 条未读到记录，"
                                    f"已持久化防重锁（acknowledged_unverified）未重复建行，请人工核对钉钉主表。"
                                    f"首个路径：{still_unseen[0].abs_path}"
                                )
                                monitor.emit(
                                    "failed",
                                    done_count=len(rid_by_path),
                                    retryable_count=0,
                                    reason=str(err),
                                )
                                raise err
                        _report_progress(len(rid_by_path), f"已建行 {len(rid_by_path)}/{total}")

                if batch_failed:
                    continue

            # 本批全部认领完毕后，仅按 owner_id CAS 清理自己/已死残锁（绝不越权删其他活跃任务锁）
            _release_pending_locks(db, scope, seen_keys, owner_id=owner_id, confirmed_in_table=True)

            # ---------------- 阶段 2：已有行幂等更新（断网退避 + 差集核对） ----------------
            pending_updates: list[tuple[str, VideoItem]] = [
                (rid_by_path[it.abs_path], it)
                for it in items
                if path_key(it.abs_path) in needs_update_keys
            ]
            while pending_updates:
                monitor.check_stopped()
                monitor.emit(
                    "running",
                    done_count=total - len(pending_updates),
                    retryable_count=len(pending_updates),
                    reason=f"正在更新已有记录（剩余 {len(pending_updates)} 条）",
                )
                group = pending_updates[:dws.WRITE_CHUNK]
                batch_payload = [{"recordId": rid, "cells": _cells_with_note(it)} for rid, it in group]
                try:
                    dws.update_main_rows(batch_payload)
                except dws.DwsError as exc:
                    if not dws.is_retryable_dws_error(exc):
                        monitor.emit(
                            "failed",
                            done_count=total - len(pending_updates),
                            retryable_count=0,
                            reason=str(exc),
                        )
                        raise
                    monitor.round_no += 1
                    monitor.wait_next_round(
                        done_count=total - len(pending_updates),
                        retryable_count=len(pending_updates),
                        reason=f"更新已有行遇网络异常，等待对账重试：{exc}",
                    )
                    while True:
                        monitor.check_stopped()
                        monitor.emit(
                            "reconciling",
                            done_count=total - len(pending_updates),
                            retryable_count=len(pending_updates),
                            reason="核对已有行更新进度",
                        )
                        try:
                            check_ids = [rid for rid, _ in pending_updates]
                            fields = list(dict.fromkeys(
                                fid for _, it in pending_updates for fid in _cells_with_note(it)
                            ))
                            recs = dws.read_records(check_ids, fields, table_id=MAIN_TABLE_ID)
                            break
                        except dws.DwsError as r_exc:
                            if not dws.is_retryable_dws_error(r_exc):
                                raise
                            monitor.wait_next_round(
                                done_count=total - len(pending_updates),
                                retryable_count=len(pending_updates),
                                reason=f"核对更新进度断网：{r_exc}",
                            )
                    by_id = {r.get("recordId"): (r.get("cells") or {}) for r in recs if r.get("recordId")}
                    remaining_upd: list[tuple[str, VideoItem]] = []
                    for rid, it in pending_updates:
                        actual = by_id.get(rid)
                        wanted = _cells_with_note(it)
                        if not isinstance(actual, dict) or not all(
                            dws.cell_to_text(actual.get(fid)).strip() == str(val).strip()
                            for fid, val in wanted.items()
                        ):
                            remaining_upd.append((rid, it))
                    if len(remaining_upd) < len(pending_updates):
                        monitor.record_progress()
                    pending_updates = remaining_upd
                    continue

                monitor.record_progress()
                pending_updates = pending_updates[len(group):]
    finally:
        with _ACTIVE_OWNERS_LOCK:
            _ACTIVE_IMPORT_OWNERS.discard(owner_id)

    plan_key_set = set(original_plan_keys)
    plan_items = [it for it in items if path_key(it.abs_path) in plan_key_set]
    new_aligned = [rid_by_path[it.abs_path] for it in plan_items]
    update_pairs = [(rid_by_path[it.abs_path], it) for it in items if path_key(it.abs_path) in needs_update_keys]

    monitor.emit(
        "done",
        done_count=total,
        retryable_count=0,
        reason=f"素材导入完成：新建 {len(plan_items)} 条，更新 {len(update_pairs)} 条",
        active=False,
    )
    _report_progress(total, f"导入完成（新建 {len(plan_items)} / 更新 {len(update_pairs)}）")
    return {
        "planned": len(plan_items),
        "updated": len(update_pairs),
        "created": len(plan_items),
        "dry_run": False,
        "plan": plan_items,
        "updates": update_pairs,
        "new_ids": list(new_aligned),
        "new_aligned": list(new_aligned),
        "rid_by_path": dict(rid_by_path),
        "rounds": monitor.round_no,
    }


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


def _record_has_attachment(record_id: str, field_id: str) -> bool | str | None:
    """只读核查指定记录的附件字段状态：
    - True      : 附件列已有值
    - False     : 记录存在且附件列为空
    - "missing" : 读回成功但目标 record_id 不存在
    - None      : 仅在可重试网络异常导致无法核查时返回
    非网络 DwsError（退出码 5、401/403、参数/权限错）严禁吞掉，直接向上抛出硬终止！
    """
    for delay in (0.0, 1.0):
        if delay:
            time.sleep(delay)
        try:
            records = dws.read_records([record_id], [field_id], table_id=MAIN_TABLE_ID)
        except dws.DwsError as exc:
            if dws.is_retryable_dws_error(exc):
                continue
            raise
        except (TimeoutError, subprocess.TimeoutExpired):
            continue
        for rec in records:
            if rec.get("recordId") == record_id:
                val = (rec.get("cells") or {}).get(field_id)
                return bool(val)
        return "missing"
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
        try:
            has_pic = _record_has_attachment(record_id, field_id)
        except dws.DwsError as check_exc:
            from . import diag
            diag.report_hint("上传主图", check_exc)
            has_pic = None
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


def attach_pic_with_retry(
    record_id: str,
    pic_path: Path,
    *,
    cancel_event: threading.Event | None = None,
    global_stop: threading.Event | None = None,
    retry_now_event: threading.Event | None = None,
    on_status=None,
    backoff_delays: tuple[float, ...] = (15, 30, 60, 120),
    max_rounds: int | None = None,
) -> bool:
    """带断网安全重试的主图上传：重传前先核查 _record_has_attachment，已有即跳过绝不重复上传。"""
    from .retry_monitor import RetryMonitor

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

    monitor = RetryMonitor(
        "import",
        f"上传主图 {record_id}",
        total_count=1,
        backoff_delays=backoff_delays,
        on_status=on_status,
        cancel_event=cancel_event,
        global_stop=global_stop,
        retry_now_event=retry_now_event,
    )
    while True:
        monitor.check_stopped()
        monitor.round_no += 1
        if max_rounds is not None and monitor.round_no > max_rounds:
            monitor.emit("failed", done_count=0, retryable_count=0, reason="主图上传超过最大重试轮次")
            return False
        try:
            has_pic = _record_has_attachment(record_id, field_id)
        except dws.DwsError as exc:
            monitor.emit("failed", done_count=0, retryable_count=0, reason=str(exc))
            raise
        if has_pic == "missing":
            err = dws.DwsError(f"主表记录 {record_id} 不存在，无法上传主图")
            monitor.emit("failed", done_count=0, retryable_count=0, reason=str(err))
            raise err
        if has_pic is True:
            monitor.emit("done", done_count=1, retryable_count=0, reason="主图已存在，无需重传", active=False)
            return True
        if has_pic is None:
            monitor.wait_next_round(
                done_count=0,
                retryable_count=1,
                reason="核查主图状态断网，等待重试",
            )
            continue

        monitor.emit("running", done_count=0, retryable_count=1, reason=f"正在上传主图 {pic.name}")
        ok, network_err = _media_command_detail(
            cmd, 120, "上传主图", f"记录：{record_id}", validator=validator, report_error=False,
        )
        if ok:
            monitor.emit("done", done_count=1, retryable_count=0, reason="主图上传完成", active=False)
            return True
        if network_err is not None and dws.is_retryable_dws_error(network_err):
            monitor.wait_next_round(
                done_count=0,
                retryable_count=1,
                reason=f"上传主图遇网络异常，等待核查重试：{network_err}",
            )
            continue
        monitor.emit("failed", done_count=0, retryable_count=0, reason="上传主图失败（非网络错误）")
        return False


def _records_missing_valid_ai(record_ids: list[str]) -> list[str]:
    """只读核查哪些记录的标题/正文/话题仍为空或含 AI 缺图报错占位文。"""
    f_title, f_body, f_tags = MAIN_FIELD["标题"], MAIN_FIELD["正文"], MAIN_FIELD["话题"]
    records = dws.read_records(record_ids, [f_title, f_body, f_tags], table_id=MAIN_TABLE_ID)
    by_id = {str(r.get("recordId") or ""): (r.get("cells") or {}) for r in records if r.get("recordId")}
    missing: list[str] = []
    for rid in record_ids:
        cells = by_id.get(rid)
        if not isinstance(cells, dict):
            missing.append(rid)
            continue
        texts = [dws.cell_to_text(cells.get(fid)).strip() for fid in (f_title, f_body, f_tags)]
        if (not all(texts)) or any(is_invalid_ai_text(t) for t in texts):
            missing.append(rid)
    return missing


def run_ai_with_retry(
    record_ids: list[str],
    *,
    cancel_event: threading.Event | None = None,
    global_stop: threading.Event | None = None,
    retry_now_event: threading.Event | None = None,
    on_status=None,
    backoff_delays: tuple[float, ...] = (15, 30, 60, 120),
    min_resubmit_interval_sec: float = 60.0,
    max_rounds: int | None = None,
) -> bool:
    """带断网安全重试的 AI 文案触发：补提前读回确认标题/正文/话题仍无效且距上次触发 >=60s，防重复扣 AI 额度。"""
    from .retry_monitor import RetryMonitor

    remaining = list(dict.fromkeys(str(r) for r in (record_ids or []) if r))[:500]
    if not remaining:
        return False
    shim = _shim_binary()
    if not shim:
        return False

    field_ids = [MAIN_FIELD["标题"], MAIN_FIELD["正文"], MAIN_FIELD["话题"]]
    total = len(remaining)
    monitor = RetryMonitor(
        "import",
        "提交 AI 文案任务",
        total_count=total,
        backoff_delays=backoff_delays,
        on_status=on_status,
        cancel_event=cancel_event,
        global_stop=global_stop,
        retry_now_event=retry_now_event,
    )
    last_trigger_ts: float | None = None

    while remaining:
        monitor.check_stopped()
        monitor.round_no += 1
        if max_rounds is not None and monitor.round_no > max_rounds:
            monitor.emit("failed", done_count=total - len(remaining), retryable_count=0, reason="提交 AI 超过最大重试轮次")
            return False

        # 补提前先读回核查是否已产出有效文案（已有即移出，绝不重复扣 AI 额度）
        try:
            still_missing = _records_missing_valid_ai(remaining)
        except dws.DwsError as exc:
            if not dws.is_retryable_dws_error(exc):
                monitor.emit("failed", done_count=total - len(remaining), retryable_count=0, reason=str(exc))
                raise
            monitor.wait_next_round(
                done_count=total - len(remaining),
                retryable_count=len(remaining),
                reason=f"核查 AI 文案状态断网，等待重试：{exc}",
            )
            continue

        if len(still_missing) < len(remaining):
            monitor.record_progress()
        remaining = still_missing
        if not remaining:
            monitor.emit("done", done_count=total, retryable_count=0, reason="全部记录已有有效文案，无需重复触发 AI", active=False)
            return True

        # 距上次触发不足 min_resubmit_interval_sec（默认 60s）时必须冷却满窗并再次读回确认
        if last_trigger_ts is not None:
            need_cool = float(min_resubmit_interval_sec) - (time.monotonic() - last_trigger_ts)
            if need_cool > 0.0:
                monitor.wait_next_round(
                    min_delay=need_cool,
                    done_count=total - len(remaining),
                    retryable_count=len(remaining),
                    reason=f"距离上次提交 AI 不足 {int(min_resubmit_interval_sec)} 秒，冷却后再核查补提",
                )
                continue

        monitor.emit(
            "running",
            done_count=total - len(remaining),
            retryable_count=len(remaining),
            reason=f"正在为 {len(remaining)} 条记录提交 AI 文案任务",
        )
        args = ["aitable", "+field-run-ai",
                "--base-id", BASE_ID, "--table-id", MAIN_TABLE_ID,
                "--field-ids", ",".join(field_ids),
                "--record-ids", ",".join(remaining),
                "--yes", "--format", "json"]
        args.extend(dws.cli_network_args(shim, args, http_timeout=120))
        ok, network_err = _media_command_detail(
            [shim, *args], 240, "提交 AI 文案任务", f"本组记录数：{len(remaining)}",
            validator=lambda p: _ai_receipt_ok(p, expected_field_ids=field_ids),
            report_error=False,
        )
        last_trigger_ts = time.monotonic()
        if ok:
            monitor.emit("done", done_count=total, retryable_count=0, reason="AI 文案任务已确认受理", active=False)
            return True
        if network_err is not None and dws.is_retryable_dws_error(network_err):
            monitor.wait_next_round(
                min_delay=max(0.0, float(min_resubmit_interval_sec)),
                done_count=total - len(remaining),
                retryable_count=len(remaining),
                reason=f"提交 AI 任务遇网络异常，冷却核查后再决定是否补提：{network_err}",
            )
            continue
        monitor.emit("failed", done_count=total - len(remaining), retryable_count=0, reason="提交 AI 任务失败（非网络错误）")
        return False
    return True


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
            if proc.returncode == 5:
                exc = dws.DwsError(dws.EXIT_CODE_5_HINT, None)
                exc.returncode = 5
                exc.request_diagnostic = (
                    f"dws media：{title}；尝试 {attempt}；耗时 {time.monotonic() - started:.1f} 秒；"
                    f"单次进程时限 {timeout} 秒；退出码 5"
                )
                exc.batch_diagnostic = context
                diag.report_hint(title, exc)
                return False, None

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
