# -*- coding: utf-8 -*-
"""当批运行日志记录与一键导出（供定位故障与修复 bug）。

设计要点：
- 每次启动在 log_dir() 建立一份会话日志，自动滚动保留最近 20 份；
- 每次开始新批次（导入/排期/更新/发布）标记批次起点，点击【导出当前日志】时
  默认只导出当批运行的实时日志及当批期间关联的日志片段，避免夹带历史噪音；
- 导出前对 cookie / token / authorization / password 等敏感信息脱敏。
"""
from __future__ import annotations

import datetime as _dt
import os
import platform
import re
import tempfile
import threading
from collections import deque
from pathlib import Path

from . import __version__
from .settings import app_dir, ffmpeg_exe, log_dir, work_dir

_LOCK = threading.Lock()
_SESSION_START = _dt.datetime.now().astimezone()
_SESSION_STAMP = _SESSION_START.strftime("%Y%m%d_%H%M%S")
_SESSION_FILE: Path | None = None
_MAX_MEMORY_LINES = 4000
_KEEP_SESSION_FILES = 20

_ENTRIES: deque[tuple[int, str]] = deque(maxlen=_MAX_MEMORY_LINES)
_SEQ = 0
_BATCH_START_SEQ = 0
_BATCH_START_TIME = _SESSION_START
_BATCH_LABEL = "本次启动"
_BATCH_META: dict = {}

_SENSITIVE_PATTERNS = (
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}"), "Bearer [已脱敏]"),
    (re.compile(r"(?i)(cookie|set-cookie|authorization|token|password|passwd|secret|api[_-]?key)\s*([:=])\s*(?:Bearer\s+)?([^\s,;\"'\]\}]+)"),
     r"\1\2[已脱敏]"),
)


def sanitize(text: str) -> str:
    """过滤凭据与登录态字段，避免导出日志泄露敏感信息。"""
    out = str(text or "")
    for pat, repl in _SENSITIVE_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _ensure_session_file() -> Path | None:
    global _SESSION_FILE
    if _SESSION_FILE is not None:
        return _SESSION_FILE
    try:
        folder = log_dir()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"session_{_SESSION_STAMP}_{os.getpid()}.log"
        _SESSION_FILE = path
        _prune_old_sessions(folder, keep=_KEEP_SESSION_FILES)
        return path
    except OSError:
        return None


def _prune_old_sessions(folder: Path, *, keep: int) -> None:
    try:
        files = sorted(folder.glob("session_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[keep:]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def reset_for_tests() -> None:
    """仅供单元测试重置内存态。"""
    global _SESSION_FILE, _SEQ, _BATCH_START_SEQ, _BATCH_START_TIME, _BATCH_LABEL, _BATCH_META
    with _LOCK:
        _SESSION_FILE = None
        _ENTRIES.clear()
        _SEQ = 0
        _BATCH_START_SEQ = 0
        _BATCH_START_TIME = _dt.datetime.now().astimezone()
        _BATCH_LABEL = "本次启动"
        _BATCH_META = {}


def start_batch(label: str, meta: dict | None = None) -> None:
    """标记新一批次开始，后续导出默认以此次为起点。"""
    global _BATCH_START_SEQ, _BATCH_START_TIME, _BATCH_LABEL, _BATCH_META
    now = _dt.datetime.now().astimezone()
    with _LOCK:
        _BATCH_START_SEQ = _SEQ + 1
        _BATCH_START_TIME = now
        _BATCH_LABEL = (label or "当前批次").strip()
        _BATCH_META = dict(meta or {})
    record("批次", f"===== 开始批次：{label} =====")
    if meta:
        pairs = "，".join(f"{k}={v}" for k, v in meta.items())
        record("批次", f"批次参数：{pairs}")


def record(source: str, message: str, *, level: str = "INFO") -> None:
    """记录一条带时间戳的运行日志，并追加到当前会话日志文件。"""
    global _SEQ
    text = sanitize(message).rstrip()
    if not text:
        return
    now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tag = (source or "系统").strip()
    lvl = (level or "INFO").strip().upper()
    lines = [f"[{now}] [{lvl}] [{tag}] {ln}" for ln in text.splitlines() if ln.strip()]
    if not lines:
        return
    with _LOCK:
        for ln in lines:
            _SEQ += 1
            _ENTRIES.append((_SEQ, ln))
        sf = _ensure_session_file()
        if sf is not None:
            try:
                with sf.open("a", encoding="utf-8") as fh:
                    fh.write("\n".join(lines) + "\n")
            except OSError:
                pass


def current_batch_lines() -> list[str]:
    """返回当批运行的所有内存日志行；若当批尚无记录则回退本次启动全部记录。"""
    with _LOCK:
        picked = [line for seq, line in _ENTRIES if seq >= _BATCH_START_SEQ]
        if not picked:
            picked = [line for _, line in _ENTRIES]
        return list(picked)


def default_export_name() -> str:
    stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"一键分发日志_当前批次_{stamp}.txt"


def _tail_text(path: Path, *, max_bytes: int = 32768, max_lines: int = 160) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            raw = fh.read()
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        if size > max_bytes and len(lines) > 1:
            lines = lines[1:]
        if len(lines) > max_lines:
            lines = ["…（较早内容已省略）", *lines[-max_lines:]]
        return sanitize("\n".join(lines).strip())
    except OSError as exc:
        return f"（读取失败：{exc}）"


def _collect_related_logs(since_ts: float) -> list[tuple[str, str]]:
    """收集当批启动时间之后更新过的关键日志文件片段。"""
    out: list[tuple[str, str]] = []
    folder = log_dir()
    # 留 2 秒宽限，防止文件系统时间戳精度误差
    cutoff = since_ts - 2.0

    def add_if_recent(path: Path, title: str, *, always: bool = False, max_lines: int = 120):
        if not path.is_file():
            return
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return
        if always or mtime >= cutoff:
            ts = _dt.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
            body = _tail_text(path, max_lines=max_lines)
            if body:
                out.append((f"{title}（{path.name}，更新于 {ts}）", body))

    # 1. 本批期间写入的错误报告（logs/errors/*.txt）
    err_dir = folder / "errors"
    if err_dir.is_dir():
        try:
            err_files = sorted(err_dir.glob("*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)
            for p in err_files[:8]:
                add_if_recent(p, "错误报告", max_lines=100)
        except OSError:
            pass

    # 2. 本批期间产生的平台发布日志（tmall_*.log / douyin_*.log）
    if folder.is_dir():
        try:
            pub_logs = [p for p in folder.iterdir()
                        if p.is_file() and p.suffix.lower() == ".log"
                        and (p.name.startswith("tmall_") or p.name.startswith("douyin_"))]
            pub_logs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            for p in pub_logs[:6]:
                add_if_recent(p, "平台发布日志", max_lines=120)
        except OSError:
            pass

    # 3. 对照表更新 / 光合复查 / 自检日志
    add_if_recent(folder / "product_map_update.log", "商品对照表更新日志", max_lines=100)
    add_if_recent(folder / "光合自动复查.log", "光合自动复查日志", max_lines=60)
    add_if_recent(app_dir() / "selftest.log", "最近一次环境自检", always=True, max_lines=60)
    return out


def _catalog_summary() -> str:
    p = work_dir() / "shop_catalog_api.csv"
    if not p.is_file():
        return "不存在（将自动尝试从视频抽帧或抓取抖店目录）"
    try:
        st = p.stat()
        ts = _dt.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        lines = sum(1 for _ in p.open("r", encoding="utf-8-sig", errors="replace"))
        return f"存在（约 {max(0, lines - 1)} 行，更新于 {ts}）"
    except OSError as exc:
        return f"存在但读取失败：{exc}"


def build_export_text() -> tuple[str, int]:
    """拼装当前批次完整可排查日志文本，返回 (全文, 实时日志条数)。"""
    from . import batchlog

    now = _dt.datetime.now().astimezone()
    with _LOCK:
        batch_label = _BATCH_LABEL
        batch_start = _BATCH_START_TIME
        batch_meta = dict(_BATCH_META)
        session_file = _SESSION_FILE
    lines = current_batch_lines()
    batch = batchlog.load()
    ff = ffmpeg_exe()
    sections: list[str] = []

    header = [
        f"一键分发工具 v{__version__} · 当前批次运行日志",
        f"导出时间：{now.isoformat(timespec='seconds')}",
        f"系统信息：{platform.system()} {platform.version()}（Python {platform.python_version()}）",
        f"程序目录：{app_dir()}",
        f"数据目录：{work_dir()}",
        f"ffmpeg：{ff}（{'存在' if ff.is_file() else '缺失'}）",
        f"抖店目录快照：{_catalog_summary()}",
        f"会话日志文件：{session_file or '未落盘'}",
        f"当前批次：{batch_label}（开始于 {batch_start.strftime('%Y-%m-%d %H:%M:%S')}）",
    ]
    if batch_meta:
        header.append("批次参数：" + "，".join(f"{k}={sanitize(str(v))}" for k, v in batch_meta.items()))
    sections.append("\n".join(header))

    # 最近一次写入钉钉的批次元数据
    if batch:
        rids = batch.get("recordIds") or []
        days = batch.get("days") or []
        b_lines = [
            "=== 最近写入批次元数据（last_batch.json）===",
            f"写入时间：{batch.get('written_at') or '-'}",
            f"记录条数：{len(rids)}",
            f"起始日期：{batch.get('base_date') or '-'}",
        ]
        if days:
            b_lines.append("排期天数：" + "；".join(
                f"{d.get('label', '-')}({d.get('count', 0)}条)" for d in days[:15]))
        if rids:
            preview = ", ".join(str(x) for x in rids[:20])
            suffix = f" … 共 {len(rids)} 条" if len(rids) > 20 else ""
            b_lines.append(f"recordIds：{preview}{suffix}")
        sections.append("\n".join(b_lines))

    # 当批实时日志
    body_lines = ["=== 当批实时运行日志 ==="]
    if lines:
        body_lines.extend(lines)
    else:
        body_lines.append("（本会话尚无操作日志记录）")
    sections.append("\n".join(body_lines))

    # 关联文件日志
    related = _collect_related_logs(batch_start.timestamp())
    for title, content in related:
        sections.append(f"=== {title} ===\n{content}")

    text = "\n\n".join(sections) + "\n"
    return text, len(lines)


def export_current_batch(dest: Path) -> dict:
    """将当前批次运行日志原子写入指定路径（UTF-8 with BOM，兼容 Windows 记事本）。"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    text, line_count = build_export_text()
    with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".runlog_", suffix=".tmp", delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        staged.write_text(text, encoding="utf-8-sig")
        staged.replace(dest)
    finally:
        staged.unlink(missing_ok=True)
    return {"path": dest, "lines": line_count, "bytes": dest.stat().st_size}
