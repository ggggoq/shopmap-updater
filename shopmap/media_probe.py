# -*- coding: utf-8 -*-
"""只读视频体检：解析视频元数据、按淘宝光合硬规格前置核验、查同批重复视频。

设计原则：
- 全程严格只读，不解码整条视频（仅 `ffmpeg -hide_banner -i <file>` 读容器头元数据）；
- 全程静默 `creationflags=NO_WINDOW` + `stdin=DEVNULL` + 单文件超时保护；
- 安全降级：文件不可达、`ffmpeg.exe` 缺失、超时或无法解析时返回 `None` / 空列表，
  绝不抛未捕获异常、绝不误拦正常视频。
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from . import lifecycle
from . import settings
from .settings import NO_WINDOW

TMALL_MIN_DURATION_S = 5.0
TMALL_MAX_DURATION_S = 900.0  # 15 分钟
TMALL_MIN_SHORT_SIDE = 720
TMALL_MAX_SIZE_BYTES = int(1.5 * 1024 * 1024 * 1024)  # 1.5 GB

_CACHE_LOCK = threading.Lock()
_PROBE_CACHE: dict[tuple[str, int, int], "VideoInfo"] = {}
_MAX_CACHE_SIZE = 2048

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
_VIDEO_STREAM_RE = re.compile(r"^\s*Stream\s+#\d+:\d+.*?:\s*Video:\s*(.+)$", re.M)
_ANY_STREAM_RE = re.compile(r"^\s*Stream\s+#\d+:\d+", re.M)
_DIM_RE = re.compile(r"(?:^|[,\s])([1-9]\d{1,4})x([1-9]\d{1,4})(?=[,\s\[]|$)")

_IO_ERROR_RE = re.compile(
    r"No such file or directory|Permission denied|Input/output error|"
    r"Resource temporarily unavailable|Connection timed out|Network is unreachable|"
    r"No such device",
    re.I,
)
_CORRUPT_RE = re.compile(
    r"Invalid data found when processing input|moov atom not found|"
    r"Invalid NAL unit|could not find codec parameters",
    re.I,
)

_QUICK_HASH_CHUNK = 64 * 1024
_FULL_HASH_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class VideoInfo:
    path: Path
    size_bytes: int
    duration_s: float | None = None
    width: int | None = None
    height: int | None = None
    has_video: bool = True
    corrupted: bool = False
    error: str = ""


def clear_cache() -> None:
    """清空内存元数据缓存（主要供测试使用）。"""
    with _CACHE_LOCK:
        _PROBE_CACHE.clear()


def _parse_ffmpeg_output(path: Path, size_bytes: int, text: str) -> VideoInfo | None:
    """解析 `ffmpeg -hide_banner -i` 的 stderr/stdout 输出。"""
    if not text or not text.strip():
        return None

    has_input = "Input #0" in text
    if not has_input:
        if _IO_ERROR_RE.search(text):
            return None
        m_corrupt = _CORRUPT_RE.search(text)
        if m_corrupt:
            return VideoInfo(
                path=path,
                size_bytes=size_bytes,
                duration_s=None,
                width=None,
                height=None,
                has_video=False,
                corrupted=True,
                error=m_corrupt.group(0),
            )
        return None

    duration_s: float | None = None
    m_dur = _DURATION_RE.search(text)
    if m_dur:
        try:
            hours = int(m_dur.group(1))
            minutes = int(m_dur.group(2))
            seconds = float(m_dur.group(3))
            duration_s = hours * 3600.0 + minutes * 60.0 + seconds
        except ValueError:
            duration_s = None

    video_streams = _VIDEO_STREAM_RE.findall(text)
    any_streams = bool(_ANY_STREAM_RE.search(text))

    width: int | None = None
    height: int | None = None
    if video_streams:
        # 跳过封面附带图 (attached pic)，优先取第一条真实视频画面轨
        preferred = [s for s in video_streams if "attached pic" not in s.lower()]
        candidates = preferred or video_streams
        for stream_desc in candidates:
            m_dim = _DIM_RE.search(stream_desc)
            if m_dim:
                try:
                    w = int(m_dim.group(1))
                    h = int(m_dim.group(2))
                    if w > 0 and h > 0:
                        width, height = w, h
                        break
                except ValueError:
                    continue
        return VideoInfo(
            path=path,
            size_bytes=size_bytes,
            duration_s=duration_s,
            width=width,
            height=height,
            has_video=True,
            corrupted=False,
        )

    # 已识别到容器 Input #0，但完全没有 Video 流（例如纯音频或损坏头）
    corrupt_match = _CORRUPT_RE.search(text)
    if any_streams or corrupt_match:
        return VideoInfo(
            path=path,
            size_bytes=size_bytes,
            duration_s=duration_s,
            width=None,
            height=None,
            has_video=False,
            corrupted=bool(corrupt_match),
            error=corrupt_match.group(0) if corrupt_match else "no video stream",
        )

    return None


def _resolve_cancel(cancel_check=None):
    """构造跨线程可用的取消检查函数（同时响应线程局部 lifecycle.stopping 与显式回调）。"""
    stop_event = getattr(lifecycle._local, "stop", None)

    def _is_cancelled() -> bool:
        if stop_event is not None and stop_event.is_set():
            return True
        try:
            if lifecycle.stopping():
                return True
        except Exception:
            pass
        if cancel_check is not None:
            try:
                return bool(cancel_check())
            except Exception:
                return False
        return False

    return _is_cancelled


def format_short_duration(dur: float) -> str:
    """格式化 < 5.0s 的视频时长，防止进位显示成 5.0 秒造成文案自相矛盾。"""
    if dur >= 4.995:
        return "4.99"
    if dur >= 4.95:
        return f"{dur:.2f}"
    return f"{dur:.1f}"


def format_long_duration_min(dur: float) -> str:
    """格式化 > 900.0s 的视频时长（分钟），防止舍入显示成 15.0 分钟。"""
    mins = dur / 60.0
    if mins < 15.005:
        return "15.01"
    if mins < 15.05:
        return f"{mins:.2f}"
    return f"{mins:.1f}"


def format_oversize_gb(size_bytes: int) -> str:
    """格式化 > 1.5 GB 的体积，防止舍入显示成 1.50 GB。"""
    size_gb = size_bytes / (1024 ** 3)
    if size_gb < 1.5005:
        return "1.501"
    if size_gb < 1.505:
        return f"{size_gb:.3f}"
    return f"{size_gb:.2f}"


def probe_video(path: str | Path, *, timeout: float = 8.0, cancel_check=None) -> VideoInfo | None:
    """只读探测单个视频文件的时长、分辨率、体积与画面轨状态。

    按 `(os.path.normcase(os.path.abspath(str(p))), stat.st_mtime_ns, stat.st_size)` 做线程安全内存缓存。
    任意外部故障（文件不存在 / ffmpeg 缺失 / 超时 / 无法解析）均安全降级返回 `None`。
    """
    is_cancelled = _resolve_cancel(cancel_check)
    if is_cancelled():
        return None
    try:
        p = Path(path)
        st = p.stat()
        if not p.is_file():
            return None
    except OSError:
        return None

    cache_key = (os.path.normcase(os.path.abspath(str(p))), st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        cached = _PROBE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    if is_cancelled():
        return None

    try:
        ff = Path(settings.ffmpeg_exe())
        if not ff.is_file():
            return None
    except Exception:
        return None

    try:
        proc = subprocess.run(
            [str(ff), "-hide_banner", "-i", str(p)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    output = (proc.stderr or "") + ("\n" + proc.stdout if proc.stdout else "")
    info = _parse_ffmpeg_output(p, st.st_size, output)
    if info is not None:
        with _CACHE_LOCK:
            if len(_PROBE_CACHE) >= _MAX_CACHE_SIZE:
                _PROBE_CACHE.clear()
            _PROBE_CACHE[cache_key] = info
    return info


def check_tmall_video(path: str | Path, *, info: VideoInfo | None = None,
                      timeout: float = 8.0) -> list[str]:
    """按淘宝光合硬规格核验单个视频，返回中文违规原因列表（空列表 = 合规或无法判定不拦截）。"""
    if info is None:
        info = probe_video(path, timeout=timeout)
    if info is None:
        return []

    issues: list[str] = []
    if info.corrupted or not info.has_video:
        issues.append("视频文件损坏或缺少视频画面轨")
        return issues

    if info.duration_s is not None:
        if info.duration_s < TMALL_MIN_DURATION_S:
            issues.append(f"视频时长仅 {format_short_duration(info.duration_s)} 秒，低于淘宝光合最低 5 秒要求")
        elif info.duration_s > TMALL_MAX_DURATION_S:
            issues.append(f"视频时长 {format_long_duration_min(info.duration_s)} 分钟，超过淘宝光合最长 15 分钟限制")

    if info.width is not None and info.height is not None:
        if min(info.width, info.height) < TMALL_MIN_SHORT_SIDE:
            issues.append(f"视频分辨率 {info.width}×{info.height} 低于淘宝光合最低 720p 要求")

    if info.size_bytes > TMALL_MAX_SIZE_BYTES:
        issues.append(f"视频体积 {format_oversize_gb(info.size_bytes)} GB，超过淘宝光合 1.5 GB 上限")

    return issues


def _quick_fingerprint(path: Path, size: int, *, cancel_check=None) -> str | None:
    """读取文件头 64KB + 尾 64KB 计算快速指纹，避免无重复文件做全量读盘。"""
    is_cancelled = _resolve_cancel(cancel_check)
    if is_cancelled():
        return None
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            if is_cancelled():
                return None
            head = fh.read(_QUICK_HASH_CHUNK)
            h.update(head)
            if size > _QUICK_HASH_CHUNK:
                if is_cancelled():
                    return None
                tail_pos = max(_QUICK_HASH_CHUNK, size - _QUICK_HASH_CHUNK)
                fh.seek(tail_pos)
                h.update(fh.read(_QUICK_HASH_CHUNK))
        return h.hexdigest()
    except OSError:
        return None


def _full_sha256(path: Path, *, cancel_check=None) -> str | None:
    is_cancelled = _resolve_cancel(cancel_check)
    if is_cancelled():
        return None
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            while True:
                if is_cancelled():
                    return None
                chunk = fh.read(_FULL_HASH_CHUNK)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def find_duplicate_videos(paths: Iterable[str | Path], *, cancel_check=None) -> list[list[Path]]:
    """找出内容完全相同的重复视频分组。

    算法：按文件字节大小分组（跳过不存在或 0 字节文件）→ 同大小组仅做头尾 64KB 快速指纹
    → 仅对快速指纹仍碰撞的候选做全量 SHA-256 精确核验。
    """
    is_cancelled = _resolve_cancel(cancel_check)
    by_size: dict[int, list[Path]] = {}
    seen_norm: set[str] = set()
    for raw in paths:
        if is_cancelled():
            return []
        try:
            p = Path(raw)
            norm = os.path.normcase(os.path.abspath(str(p)))
            if norm in seen_norm:
                continue
            seen_norm.add(norm)
            st = p.stat()
            if not p.is_file() or st.st_size <= 0:
                continue
        except OSError:
            continue
        by_size.setdefault(st.st_size, []).append(p)

    dup_groups: list[list[Path]] = []
    for size, same_size in by_size.items():
        if is_cancelled():
            return []
        if len(same_size) < 2:
            continue
        by_quick: dict[str, list[Path]] = {}
        for p in same_size:
            if is_cancelled():
                return []
            fp = _quick_fingerprint(p, size, cancel_check=is_cancelled)
            if fp is not None:
                by_quick.setdefault(fp, []).append(p)
        for quick_group in by_quick.values():
            if is_cancelled():
                return []
            if len(quick_group) < 2:
                continue
            by_full: dict[str, list[Path]] = {}
            for p in quick_group:
                if is_cancelled():
                    return []
                digest = _full_sha256(p, cancel_check=is_cancelled)
                if digest is not None:
                    by_full.setdefault(digest, []).append(p)
            for full_group in by_full.values():
                if len(full_group) >= 2:
                    dup_groups.append(full_group)

    return dup_groups


def audit_videos(paths: Iterable[str | Path], *, max_workers: int = 4,
                 timeout: float = 8.0, cancel_check=None) -> dict:
    """并发只读体检一批视频：返回元数据、淘宝光合规格告警与重复视频分组。"""
    is_cancelled = _resolve_cancel(cancel_check)
    path_list = [Path(p) for p in paths]
    infos: dict[str, VideoInfo | None] = {}
    if path_list and not is_cancelled():
        workers = max(1, min(int(max_workers), len(path_list)))
        pool = ThreadPoolExecutor(max_workers=workers)
        futures: list[tuple[Path, object]] = []
        try:
            for p in path_list:
                if is_cancelled():
                    break
                futures.append((p, pool.submit(probe_video, p, timeout=timeout, cancel_check=is_cancelled)))
            for p, fut in futures:
                if is_cancelled():
                    fut.cancel()
                    continue
                try:
                    infos[str(p)] = fut.result()
                except Exception:
                    infos[str(p)] = None
        finally:
            if is_cancelled():
                for _, fut in futures:
                    fut.cancel()
            pool.shutdown(wait=not is_cancelled(), cancel_futures=True)

    tmall_issues: dict[str, list[str]] = {}
    media_warnings: list[dict] = []
    for p in path_list:
        if is_cancelled():
            break
        key = str(p)
        info = infos.get(key)
        issues = check_tmall_video(p, info=info, timeout=timeout) if info is not None else []
        if issues:
            tmall_issues[key] = issues
            media_warnings.append({
                "path": key,
                "name": p.name,
                "issues": list(issues),
                "duration_s": info.duration_s if info is not None else None,
                "width": info.width if info is not None else None,
                "height": info.height if info is not None else None,
                "size_bytes": info.size_bytes if info is not None else 0,
            })

    duplicate_groups = [] if is_cancelled() else find_duplicate_videos(path_list, cancel_check=is_cancelled)
    return {
        "infos": infos,
        "tmall_issues": tmall_issues,
        "media_warnings": media_warnings,
        "duplicate_groups": duplicate_groups,
    }
