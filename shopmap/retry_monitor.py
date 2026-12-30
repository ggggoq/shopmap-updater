"""断网自动监控与安全轮询重试核心引擎（线程安全、Tk 无关）+ 补写原子落盘。

设计原则：
- 零 Tk / GUI 依赖，所有状态以不可变快照（MonitorSnapshot）经 MonitorHub 向外推送；
- 每个监控任务持有独立 cancel_event 与 retry_now_event，request_stop() 绝不触碰全局 Workers.stop；
- 所有等待一律走 Event.wait 分片监听（严禁 time.sleep(N)），取消/立即重试响应 < 0.25s；
- 阶梯退避 BACKOFF_DELAYS = (15, 30, 60, 120)，连续无进展递增封顶 120s，任何正向进展立即归零；
- 待补写记录通过 PendingWritebackStore 跨进程/跨实例加锁 + 版本校验 + 冲突隔离 + 严格返回值验收落盘。
"""
from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from . import settings
from .lifecycle import WorkStopped

if os.name == "nt":
    import msvcrt
else:
    import fcntl  # type: ignore[import-not-found]

BACKOFF_DELAYS: tuple[int, ...] = (15, 30, 60, 120)
MAX_FINISHED_HISTORY = 10

VALID_KINDS = frozenset({
    "publish",
    "write_plan",
    "import",
    "review_save",
    "map_update",
})

VALID_PHASES = frozenset({
    "running",
    "waiting",
    "reconciling",
    "writeback",
    "done",
    "paused_login",
    "stopped",
    "failed",
})


class MonitorStopped(WorkStopped):
    """单任务监控取消异常（继承 WorkStopped，便于 Workers 静默退出或调用方显式捕获）。"""


class WritebackStoreError(RuntimeError):
    """待补写队列文件加锁失败、文件损坏或状态异常（必须阻断静默覆盖/真实发布）。"""


@dataclass
class MonitorSnapshot:
    task_id: str
    kind: str
    title: str
    phase: str = "running"
    round_no: int = 1
    done_count: int = 0
    total_count: int = 0
    retryable_count: int = 0
    blocked_count: int = 0
    countdown_sec: int = 0
    reason: str = ""
    detail: str = ""
    active: bool = True
    can_retry_now: bool = False
    can_stop: bool = True


def _is_stopped(cancel_event: threading.Event | None,
                global_stop: threading.Event | None) -> bool:
    if cancel_event is not None and cancel_event.is_set():
        return True
    if global_stop is not None and global_stop.is_set():
        return True
    return False


def wait_interruptible(
    seconds: float,
    *,
    cancel_event: threading.Event | None = None,
    global_stop: threading.Event | None = None,
    retry_now_event: threading.Event | None = None,
    wake_event: threading.Event | None = None,
    tick_cb: Callable[[int], None] | None = None,
    tick_interval: float = 0.25,
) -> str:
    """可瞬间中断的倒计时等待（严禁 time.sleep(N)）。

    返回值：
    - "stopped"   : cancel_event 或 global_stop 置位
    - "retry_now" : retry_now_event 置位（已自动 clear）
    - "elapsed"   : 等待时间自然耗尽
    """
    if _is_stopped(cancel_event, global_stop):
        return "stopped"
    if retry_now_event is not None and retry_now_event.is_set():
        retry_now_event.clear()
        return "retry_now"
    total = float(seconds or 0.0)
    if total <= 0.0:
        if tick_cb is not None:
            try:
                tick_cb(0)
            except Exception:
                pass
        return "elapsed"

    step_cap = max(0.01, min(float(tick_interval), 0.25))
    multi_wait = wake_event is None and sum(
        1 for ev in (cancel_event, global_stop, retry_now_event) if ev is not None
    ) > 1
    poll_slice = min(step_cap, 0.05) if multi_wait else step_cap
    local_idle = threading.Event() if (wake_event is None and cancel_event is None
                                       and global_stop is None and retry_now_event is None) else None
    deadline = time.monotonic() + total
    last_reported: int | None = None

    while True:
        if _is_stopped(cancel_event, global_stop):
            return "stopped"
        if retry_now_event is not None and retry_now_event.is_set():
            retry_now_event.clear()
            return "retry_now"

        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            if tick_cb is not None and last_reported != 0:
                try:
                    tick_cb(0)
                except Exception:
                    pass
            return "elapsed"

        rem_int = max(1, int(math.ceil(remaining)))
        if tick_cb is not None and rem_int != last_reported:
            last_reported = rem_int
            try:
                tick_cb(rem_int)
            except Exception:
                pass

        wait_sec = min(poll_slice, remaining)
        if wake_event is not None:
            wake_event.clear()
            if _is_stopped(cancel_event, global_stop):
                return "stopped"
            if retry_now_event is not None and retry_now_event.is_set():
                retry_now_event.clear()
                return "retry_now"
            slice_sec = min(wait_sec, 0.05) if global_stop is not None else wait_sec
            wake_event.wait(slice_sec)
        elif cancel_event is not None:
            cancel_event.wait(wait_sec)
        elif retry_now_event is not None:
            retry_now_event.wait(wait_sec)
        elif global_stop is not None:
            global_stop.wait(wait_sec)
        else:
            assert local_idle is not None
            local_idle.wait(wait_sec)


class MonitorHandle:
    """单个监控任务的控制句柄，隔离局部取消与立即重试信号。"""

    def __init__(
        self,
        task_id: str | None = None,
        *,
        kind: str = "publish",
        title: str = "",
        backoff_delays: tuple[float, ...] = BACKOFF_DELAYS,
        cancel_event: threading.Event | None = None,
        retry_now_event: threading.Event | None = None,
        hub: "MonitorHub | None" = None,
    ) -> None:
        self.task_id = task_id or f"{kind}-{uuid.uuid4().hex[:10]}"
        self.kind = kind
        self.title = title
        self.backoff_delays: tuple[float, ...] = tuple(backoff_delays) or tuple(BACKOFF_DELAYS)
        self.cancel_event: threading.Event = cancel_event if cancel_event is not None else threading.Event()
        self.retry_now_event: threading.Event = retry_now_event if retry_now_event is not None else threading.Event()
        self._wake_event = threading.Event()
        self._lock = threading.Lock()
        self._backoff_idx: int = 0
        self._hub = hub

    def request_stop(self) -> None:
        """仅置位当前任务 cancel_event，绝不置位全局 Workers.stop。"""
        self.cancel_event.set()
        self._wake_event.set()

    def request_retry_now(self) -> None:
        """打断当前等待，立即进入下一轮对账/重试。"""
        self.retry_now_event.set()
        self._wake_event.set()

    def is_stopped(self, global_stop: threading.Event | None = None) -> bool:
        return _is_stopped(self.cancel_event, global_stop)

    @property
    def backoff_index(self) -> int:
        with self._lock:
            return self._backoff_idx

    def record_progress(self) -> None:
        """本轮取得任意正向进展（成功/写回/建行）后立即重置退避索引为 0。"""
        with self._lock:
            self._backoff_idx = 0

    def next_backoff_delay(self, *, made_progress: bool = False) -> float:
        """返回本轮等待时长并递增退避索引（封顶末尾值）；若本轮有进展先重置为 0。"""
        with self._lock:
            if made_progress:
                self._backoff_idx = 0
            idx = min(self._backoff_idx, len(self.backoff_delays) - 1)
            delay = float(self.backoff_delays[idx])
            if not made_progress:
                self._backoff_idx = min(self._backoff_idx + 1, len(self.backoff_delays) - 1)
            return delay

    def peek_backoff_delay(self) -> float:
        with self._lock:
            idx = min(self._backoff_idx, len(self.backoff_delays) - 1)
            return float(self.backoff_delays[idx])

    def wait_interruptible(
        self,
        seconds: float,
        *,
        global_stop: threading.Event | None = None,
        tick_cb: Callable[[int], None] | None = None,
        tick_interval: float = 0.25,
    ) -> str:
        return wait_interruptible(
            seconds,
            cancel_event=self.cancel_event,
            global_stop=global_stop,
            retry_now_event=self.retry_now_event,
            wake_event=self._wake_event,
            tick_cb=tick_cb,
            tick_interval=tick_interval,
        )

    def publish_snapshot(self, snapshot: MonitorSnapshot) -> None:
        if self._hub is not None:
            self._hub.update(snapshot)

    def finish(self, snapshot: MonitorSnapshot | None = None) -> None:
        if self._hub is not None:
            self._hub.finish(self.task_id, snapshot)


class MonitorHub:
    """轻量线程安全监控中枢：原子写互斥预占、定向控制（禁退化全局停）、终态限额淘汰。"""

    def __init__(self, *, max_history: int = MAX_FINISHED_HISTORY) -> None:
        self._lock = threading.RLock()
        self._handles: dict[str, MonitorHandle] = {}
        self._snapshots: dict[str, MonitorSnapshot] = {}
        self._order: list[str] = []
        self._subscribers: list[Callable[[MonitorSnapshot], None]] = []
        self._max_history = max(1, int(max_history))

    def acquire_exclusive(
        self,
        kind: str,
        title: str,
        *,
        total_count: int = 0,
        backoff_delays: tuple[float, ...] | None = None,
        task_id: str | None = None,
        cancel_event: threading.Event | None = None,
        retry_now_event: threading.Event | None = None,
    ) -> MonitorHandle | None:
        """原子写互斥预占：锁内检查无活跃任务则立即创建并注册，否则返回 None 绝不注册。"""
        delays = tuple(backoff_delays) if backoff_delays is not None else BACKOFF_DELAYS
        with self._lock:
            if any(s.active for s in self._snapshots.values()):
                return None
            handle = MonitorHandle(
                task_id=task_id,
                kind=kind,
                title=title,
                backoff_delays=delays,
                cancel_event=cancel_event,
                retry_now_event=retry_now_event,
                hub=self,
            )
            snap = MonitorSnapshot(
                task_id=handle.task_id,
                kind=handle.kind,
                title=handle.title,
                phase="running",
                total_count=int(total_count),
                active=True,
                can_retry_now=False,
                can_stop=True,
            )
            self._handles[handle.task_id] = handle
            self._snapshots[handle.task_id] = replace(snap)
            if handle.task_id in self._order:
                self._order.remove(handle.task_id)
            self._order.append(handle.task_id)
            subs = list(self._subscribers)
        self._notify(subs, replace(snap))
        return handle

    def create_handle(
        self,
        kind: str,
        title: str,
        *,
        task_id: str | None = None,
        backoff_delays: tuple[float, ...] = BACKOFF_DELAYS,
        cancel_event: threading.Event | None = None,
        retry_now_event: threading.Event | None = None,
    ) -> MonitorHandle:
        handle = MonitorHandle(
            task_id=task_id,
            kind=kind,
            title=title,
            backoff_delays=backoff_delays,
            cancel_event=cancel_event,
            retry_now_event=retry_now_event,
            hub=self,
        )
        self.register(handle)
        return handle

    def register(self, handle: MonitorHandle, snapshot: MonitorSnapshot | None = None) -> MonitorHandle:
        handle._hub = self
        snap = snapshot or MonitorSnapshot(
            task_id=handle.task_id,
            kind=handle.kind,
            title=handle.title,
            phase="running",
            active=True,
            can_retry_now=False,
            can_stop=True,
        )
        with self._lock:
            self._handles[handle.task_id] = handle
            self._snapshots[handle.task_id] = replace(snap)
            if handle.task_id in self._order:
                self._order.remove(handle.task_id)
            self._order.append(handle.task_id)
            subs = list(self._subscribers)
        self._notify(subs, replace(snap))
        return handle

    def _prune_finished_unlocked(self) -> None:
        inactive_ids = [
            tid for tid in self._order
            if tid in self._snapshots and not self._snapshots[tid].active
        ]
        overflow = len(inactive_ids) - self._max_history
        if overflow > 0:
            for tid in inactive_ids[:overflow]:
                self._snapshots.pop(tid, None)
                self._handles.pop(tid, None)
                if tid in self._order:
                    self._order.remove(tid)

    def update(self, snapshot: MonitorSnapshot) -> None:
        snap = replace(snapshot)
        with self._lock:
            self._snapshots[snap.task_id] = snap
            if snap.task_id in self._order:
                self._order.remove(snap.task_id)
            self._order.append(snap.task_id)
            if not snap.active:
                self._handles.pop(snap.task_id, None)
                self._prune_finished_unlocked()
            subs = list(self._subscribers)
        self._notify(subs, replace(snap))

    def finish(self, task_id: str, snapshot: MonitorSnapshot | None = None) -> None:
        with self._lock:
            self._handles.pop(task_id, None)
            if snapshot is not None:
                snap = replace(snapshot, active=False, can_retry_now=False, can_stop=False, countdown_sec=0)
            else:
                prev = self._snapshots.get(task_id)
                snap = (
                    replace(prev, active=False, can_retry_now=False, can_stop=False, countdown_sec=0)
                    if prev is not None else None
                )
            if snap is not None:
                self._snapshots[task_id] = snap
                if task_id in self._order:
                    self._order.remove(task_id)
                self._order.append(task_id)
                self._prune_finished_unlocked()
            subs = list(self._subscribers)
        if snap is not None:
            self._notify(subs, replace(snap))

    def subscribe(self, callback: Callable[[MonitorSnapshot], None]) -> Callable[[], None]:
        with self._lock:
            if callback not in self._subscribers:
                self._subscribers.append(callback)
        return lambda: self.unsubscribe(callback)

    def unsubscribe(self, callback: Callable[[MonitorSnapshot], None]) -> None:
        with self._lock:
            try:
                self._subscribers.remove(callback)
            except ValueError:
                pass

    def get_handle(self, task_id: str) -> MonitorHandle | None:
        with self._lock:
            return self._handles.get(task_id)

    def get_snapshot(self, task_id: str) -> MonitorSnapshot | None:
        with self._lock:
            snap = self._snapshots.get(task_id)
            return replace(snap) if snap is not None else None

    def active_snapshots(self) -> list[MonitorSnapshot]:
        with self._lock:
            return [
                replace(self._snapshots[tid])
                for tid in reversed(self._order)
                if tid in self._snapshots and self._snapshots[tid].active
            ]

    def current_snapshot(self) -> MonitorSnapshot | None:
        with self._lock:
            for tid in reversed(self._order):
                snap = self._snapshots.get(tid)
                if snap is not None and snap.active:
                    return replace(snap)
            for tid in reversed(self._order):
                snap = self._snapshots.get(tid)
                if snap is not None:
                    return replace(snap)
        return None

    def is_busy(self) -> bool:
        with self._lock:
            return any(s.active for s in self._snapshots.values())

    def active_kinds(self) -> set[str]:
        with self._lock:
            return {s.kind for s in self._snapshots.values() if s.active}

    def request_stop(self, task_id: str | None = None) -> bool:
        """定向停止：显式传 task_id 但已不存在/结束时直接返回 False，严禁退化为停止其他活跃任务。"""
        with self._lock:
            if task_id is not None:
                if not str(task_id).strip():
                    return False
                h = self._handles.get(task_id)
                if h is None:
                    return False
                targets = [h]
            else:
                targets = list(self._handles.values())
        for h in targets:
            h.request_stop()
        return bool(targets)

    def request_retry_now(self, task_id: str | None = None) -> bool:
        """定向立即重试：显式传 task_id 但已不存在/结束时直接返回 False，严禁退化为唤醒其他任务。"""
        with self._lock:
            if task_id is not None:
                if not str(task_id).strip():
                    return False
                h = self._handles.get(task_id)
                if h is None:
                    return False
                targets = [h]
            else:
                targets = list(self._handles.values())
        for h in targets:
            h.request_retry_now()
        return bool(targets)

    def clear_inactive(self) -> None:
        with self._lock:
            inactive = [tid for tid, s in self._snapshots.items() if not s.active]
            for tid in inactive:
                self._snapshots.pop(tid, None)
                if tid in self._order:
                    self._order.remove(tid)

    @staticmethod
    def _notify(subs: list[Callable[[MonitorSnapshot], None]], snap: MonitorSnapshot) -> None:
        for cb in subs:
            try:
                cb(snap)
            except Exception:
                pass


def make_subtask_status_forwarder(
    hub: MonitorHub,
    parent_handle: MonitorHandle,
    *,
    title_prefix: str = "",
) -> Callable[[MonitorSnapshot], None]:
    """将子任务（建行/主图/AI/排期）发出的 on_status 安全转发到父任务句柄：
    - 强制沿用 parent_handle.task_id 与 active=True；
    - 严禁子任务 done/failed 触发 hub.finish() 或将父任务设为 active=False；
    - 子任务失败转为父任务告警信息继续运行，仅父任务外层 finally 允许 finish。
    """
    prefix = str(title_prefix or "").strip()

    def _forward(sub_snap: MonitorSnapshot) -> None:
        if hub.get_handle(parent_handle.task_id) is None:
            return
        sub_title = str(sub_snap.title or "").strip()
        if prefix:
            title = f"{prefix} · {sub_title}" if (sub_title and not sub_title.startswith(prefix)) else (sub_title or prefix)
        else:
            title = parent_handle.title or sub_title

        phase = sub_snap.phase
        reason = str(sub_snap.reason or "")
        detail = str(sub_snap.detail or "")
        countdown = max(0, int(sub_snap.countdown_sec or 0))
        can_retry_now = False

        if phase == "waiting":
            out_phase = "waiting"
            can_retry_now = True
        elif phase in ("running", "reconciling", "writeback"):
            out_phase = phase
            countdown = 0
        elif phase == "failed":
            out_phase = "running"
            countdown = 0
            reason = f"子步骤告警（继续执行）：{reason or sub_title}"
        else:
            # done / stopped / paused_login 等子任务终态绝不提前终结父任务
            out_phase = "running"
            countdown = 0

        forwarded = MonitorSnapshot(
            task_id=parent_handle.task_id,
            kind=parent_handle.kind,
            title=title,
            phase=out_phase,
            round_no=max(1, int(sub_snap.round_no or 1)),
            done_count=int(sub_snap.done_count or 0),
            total_count=int(sub_snap.total_count or 0),
            retryable_count=int(sub_snap.retryable_count or 0),
            blocked_count=int(sub_snap.blocked_count or 0),
            countdown_sec=countdown,
            reason=reason,
            detail=detail,
            active=True,
            can_retry_now=can_retry_now,
            can_stop=True,
        )
        hub.update(forwarded)

    return _forward


# 全局轻量共享中枢（供 UI 底部监控状态条、切页守卫与后台光合复查互斥查询）
default_hub = MonitorHub()


def get_hub() -> MonitorHub:
    return default_hub


# ---------------------------------------------------------------- 待补写队列持久化

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}
_FILE_LOCK_DEPTH = threading.local()


def _norm_store_path(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _get_path_lock(path: Path) -> threading.RLock:
    norm = _norm_store_path(path)
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(norm)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[norm] = lock
        return lock


@contextmanager
def _store_file_lock(path: Path, *, timeout: float = 10.0):
    """同路径进程内共享 RLock + 跨进程文件锁（支持同线程安全重入）。"""
    norm = _norm_store_path(path)
    tlock = _get_path_lock(path)
    with tlock:
        depths: dict[str, int] = getattr(_FILE_LOCK_DEPTH, "map", None)
        if depths is None:
            depths = {}
            _FILE_LOCK_DEPTH.map = depths
        cur_depth = depths.get(norm, 0)
        if cur_depth > 0:
            depths[norm] = cur_depth + 1
            try:
                yield
            finally:
                depths[norm] -= 1
            return

        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.parent / f"{path.name}.lock"
        fd = -1
        acquired = False
        deadline = time.monotonic() + max(0.2, float(timeout))
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
            try:
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
            except OSError:
                pass
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    if os.name == "nt":
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise WritebackStoreError(f"获取待补写队列文件锁超时：{lock_path}") from None
                    time.sleep(0.02)
            depths[norm] = 1
            try:
                yield
            finally:
                depths[norm] = 0
        finally:
            if acquired and fd >= 0:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    if os.name == "nt":
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


def _extract_row_work_id(row: dict[str, Any], platform: str) -> str:
    from . import dws_client

    pf = settings.PLATFORM_FIELD.get(str(platform or "").strip().lower()) or {}
    wid_fid = pf.get("workid")
    if not wid_fid:
        return ""
    cells = row.get("cells") or {}
    return dws_client.cell_to_text(cells.get(wid_fid)).strip()


_ALL_LINK_FIELDS = frozenset(
    str(pf["link"]) for pf in settings.PLATFORM_FIELD.values() if pf.get("link")
)
_AUDIT_REJECT_KEYWORDS = (
    "审核未通过",
    "审核不通过",
    "审核驳回",
    "公域审核不通过",
    "公域审核未通过",
    "驳回",
)


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError, OverflowError):
        return False


def _extract_link_url(val: Any) -> str:
    """从链接对象/单元格中提取真实 URL（规范化去首尾空格），绝不只比对显示文本。"""
    if isinstance(val, dict):
        for key in ("link", "url"):
            u = val.get(key)
            if isinstance(u, str) and u.strip():
                return u.strip()
        return ""
    return str(val or "").strip()


def _is_audit_rejected_cells(cells: dict[str, Any], platform: str) -> bool:
    """判断给定平台单元格是否处于审核驳回/未通过态。"""
    from . import dws_client

    pf = settings.PLATFORM_FIELD.get(str(platform or "").strip().lower()) or {}
    if not pf or not isinstance(cells, dict):
        return False
    for k in ("status", "fail"):
        fid = pf.get(k)
        if not fid:
            continue
        txt = dws_client.cell_to_text(cells.get(fid)).strip()
        if txt and any(w in txt for w in _AUDIT_REJECT_KEYWORDS):
            return True
    return False


def _row_matches_cells(row: dict[str, Any], cells: dict[str, Any]) -> bool:
    from .publish import rowstore

    actual = row.get("cells") or {}
    for fid, wanted in cells.items():
        got = actual.get(fid, "")
        is_link = (
            str(fid) in _ALL_LINK_FIELDS
            or (isinstance(wanted, dict) and ("link" in wanted or "url" in wanted))
            or (isinstance(got, dict) and ("link" in got or "url" in got))
        )
        if is_link:
            if _extract_link_url(got) != _extract_link_url(wanted):
                return False
            continue
        if rowstore._cmp_key(got) != rowstore._cmp_key(wanted):
            return False
    return True


def _validate_writeback_result(res: Any, cells: dict[str, Any], platform: str) -> tuple[bool, str]:
    """严格验收 write_fn 返回值：必须 dict 且 verified=True，且 skipped 不得命中任何关键列。"""
    if not isinstance(res, dict):
        return False, f"补写返回值无效（期望含 verified=True 的字典，实际 {type(res).__name__}）"
    if res.get("verified") is not True:
        return False, "补写未获得服务端读回核验（verified != True）"
    skipped = set(str(x) for x in (res.get("skipped") or ()))
    if not skipped:
        return True, ""
    cell_keys = set(cells.keys())
    if cell_keys and cell_keys.issubset(skipped):
        return False, f"补写目标列全部被跳过：{sorted(skipped)}"
    pf = settings.PLATFORM_FIELD.get(str(platform or "").strip().lower()) or {}
    critical_fields = {fid for fid in (pf.get("status"), pf.get("workid"), pf.get("link")) if fid}
    hit_critical = (cell_keys & critical_fields) & skipped
    if hit_critical:
        return False, f"补写关键列被跳过（未写回状态/作品ID列）：{sorted(hit_critical)}"
    # 对未识别平台，任意待写列被跳过均视为未完成
    if not critical_fields and (cell_keys & skipped):
        return False, f"补写目标列被跳过：{sorted(cell_keys & skipped)}"
    return True, ""


class PendingWritebackStore:
    """视频已发布成功但钉钉写回失败时的持久化补写队列。

    安全保证：
    - 同路径共享进程内 RLock + 跨进程 `.lock` 文件锁；
    - JSON 损坏绝不静默返回空字典，自动备份 `.corrupt.<ts>` 并抛 WritebackStoreError 阻断覆盖与发布；
    - 每条条目带唯一 entry_version，remove 按 expected_version / expected_work_id 条件原子删除；
    - flush_all 支持冲突核验、跳过 exclude_keys、严格验收 verified=True 与 skipped。
    """

    def __init__(self, path: Path | str | None = None, *, lock_timeout: float = 10.0) -> None:
        self._custom_path = Path(path) if path is not None else None
        self._lock_timeout = max(0.2, float(lock_timeout))

    @property
    def path(self) -> Path:
        if self._custom_path is not None:
            return self._custom_path
        return settings.work_dir() / "pending_writeback.json"

    @staticmethod
    def _key(record_id: str, platform: str) -> str:
        return f"{str(record_id).strip()}::{str(platform).strip().lower()}"

    def _backup_corrupt(self, p: Path) -> Path | None:
        backup = p.parent / f"{p.name}.corrupt.{int(time.time() * 1000)}"
        try:
            shutil.copy2(p, backup)
            return backup
        except OSError:
            return None

    def _validate_entry_fields(
        self,
        key: str,
        v: Any,
        p: Path,
    ) -> tuple[dict[str, Any], bool]:
        """严格校验单条待补写队列条目：
        - 外层键必须等于 self._key(record_id, platform)；
        - cells 必须包含该平台对应的 workid 列且值等于 work_id；
        - cells 的全部键必须属于该平台白名单列（严禁跨平台列或未知列）；
        - created_at / updated_at（若存在）必须为有限数字；
        - 任何不符自动备份 .corrupt.<ts> 并抛 WritebackStoreError；旧版缺 entry_version 在锁内迁移。
        """
        from . import dws_client

        def _fail(msg: str) -> None:
            backup = self._backup_corrupt(p)
            note = f"（已备份损坏副本至 {backup}）" if backup else ""
            raise WritebackStoreError(f"{msg}，已阻断以防丢失待补录记录{note}")

        if not isinstance(v, dict):
            _fail(f"待补写队列条目格式损坏（key={key}）")
        rid = v.get("record_id")
        plat = v.get("platform")
        wid = v.get("work_id")
        cells = v.get("cells")
        if not isinstance(rid, str) or not rid.strip():
            _fail(f"待补写队列条目缺少有效 record_id（key={key}）")
        if not isinstance(plat, str) or plat.strip().lower() not in ("tmall", "douyin"):
            _fail(f"待补写队列条目 platform 非法（key={key}, platform={plat!r}）")
        if not isinstance(wid, str) or not wid.strip():
            _fail(f"待补写队列条目缺少有效 work_id（key={key}）")
        if not isinstance(cells, dict) or not cells:
            _fail(f"待补写队列条目缺少有效 cells（key={key}）")
        rid_norm = rid.strip()
        plat_norm = plat.strip().lower()
        wid_norm = wid.strip()

        expected_key = self._key(rid_norm, plat_norm)
        if str(key) != expected_key:
            _fail(f"待补写队列外层键不匹配（key={key!r}, expected={expected_key!r}）")

        pf = settings.PLATFORM_FIELD.get(plat_norm) or {}
        wid_fid = pf.get("workid")
        allowed_fids = {str(fid) for fid in pf.values() if fid}
        if not wid_fid or wid_fid not in cells:
            _fail(f"待补写队列条目 cells 缺少必填作品 ID 列 {wid_fid!r}（key={key}）")
        cell_wid = dws_client.cell_to_text(cells.get(wid_fid)).strip()
        if cell_wid != wid_norm:
            _fail(
                f"待补写队列条目 work_id 与 cells[{wid_fid}] 自相矛盾"
                f"（key={key}, work_id={wid_norm!r}, cell={cell_wid!r}）"
            )
        bad_cols = [str(fid) for fid in cells if str(fid) not in allowed_fids]
        if bad_cols:
            _fail(f"待补写队列条目 cells 包含非法/跨平台列 {bad_cols}（key={key}, platform={plat_norm}）")

        has_version_key = "entry_version" in v
        if has_version_key:
            raw_ver = v.get("entry_version")
            if not isinstance(raw_ver, str) or not raw_ver.strip():
                _fail(f"待补写队列条目 entry_version 非法（key={key}, entry_version={raw_ver!r}）")
            if "created_at" not in v or not _is_finite_number(v["created_at"]):
                _fail(f"待补写队列条目 created_at 缺失或非法（key={key}, created_at={v.get('created_at')!r}）")
            if "updated_at" not in v or not _is_finite_number(v["updated_at"]):
                _fail(f"待补写队列条目 updated_at 缺失或非法（key={key}, updated_at={v.get('updated_at')!r}）")
            created_num = float(v["created_at"])
            upd_num = float(v["updated_at"])
            entry_ver = raw_ver.strip()
            migrated = False
        else:
            if "created_at" not in v or not _is_finite_number(v["created_at"]):
                _fail(f"待补写队列旧版条目 created_at 缺失或非法（key={key}, created_at={v.get('created_at')!r}）")
            created_num = float(v["created_at"])
            if "updated_at" in v:
                if not _is_finite_number(v["updated_at"]):
                    _fail(f"待补写队列旧版条目 updated_at 非法（key={key}, updated_at={v.get('updated_at')!r}）")
                upd_num = float(v["updated_at"])
            else:
                upd_num = created_num
            entry_ver = uuid.uuid4().hex
            migrated = True

        entry = dict(v)
        entry["record_id"] = rid_norm
        entry["platform"] = plat_norm
        entry["work_id"] = wid_norm
        entry["cells"] = dict(cells)
        entry["entry_version"] = entry_ver
        entry["created_at"] = created_num
        entry["updated_at"] = upd_num
        return entry, migrated

    def _load_unlocked(self) -> dict[str, dict[str, Any]]:
        p = self.path
        if not p.exists():
            return {}
        try:
            raw_text = p.read_text(encoding="utf-8")
            raw = json.loads(raw_text)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            backup = self._backup_corrupt(p)
            note = f"（已备份损坏副本至 {backup}）" if backup else ""
            raise WritebackStoreError(
                f"待补写队列文件读取/解析失败，已阻断以防丢失待补录记录{note}：{exc}"
            ) from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("items"), dict):
            backup = self._backup_corrupt(p)
            note = f"（已备份损坏副本至 {backup}）" if backup else ""
            raise WritebackStoreError(
                f"待补写队列文件结构损坏（缺少 items 对象），已阻断以防丢失待补录记录{note}"
            )
        out: dict[str, dict[str, Any]] = {}
        any_migrated = False
        for k, v in raw["items"].items():
            entry, migrated = self._validate_entry_fields(str(k), v, p)
            if migrated:
                any_migrated = True
            out[str(k)] = entry
        if any_migrated:
            # 锁内将旧版缺失 entry_version 的合法条目原子迁移落盘，彻底消除无版本删除路径
            self._save_unlocked(out)
        return out

    def _save_unlocked(self, items: dict[str, dict[str, Any]]) -> None:
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "items": items}
        tmp = p.parent / f".{p.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
        data = json.dumps(payload, ensure_ascii=False, indent=2)
        try:
            with tmp.open("w", encoding="utf-8") as fp:
                fp.write(data)
                fp.flush()
                try:
                    os.fsync(fp.fileno())
                except OSError:
                    pass
            os.replace(tmp, p)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def verify_integrity(self) -> int:
        """显式校验队列文件完整性并返回条目数；文件损坏将抛 WritebackStoreError。"""
        with _store_file_lock(self.path, timeout=self._lock_timeout):
            return len(self._load_unlocked())

    def record(
        self,
        record_id: str,
        platform: str,
        work_id: str,
        cells: dict[str, Any],
        title: str = "",
    ) -> dict[str, Any]:
        """写入/更新待补写条目并原子落盘（每条附带唯一 entry_version）。"""
        from . import dws_client

        rid = str(record_id or "").strip()
        plat = str(platform or "").strip().lower()
        wid = str(work_id or "").strip()
        if not rid or plat not in ("tmall", "douyin") or not wid or not isinstance(cells, dict) or not cells:
            raise ValueError("record_id、platform(tmall/douyin)、work_id 与 cells 均须有效且非空")
        pf = settings.PLATFORM_FIELD.get(plat) or {}
        wid_fid = pf.get("workid")
        allowed_fids = {str(fid) for fid in pf.values() if fid}
        if not wid_fid or wid_fid not in cells:
            raise ValueError(f"cells 必须包含平台作品 ID 列 {wid_fid!r}")
        cell_wid = dws_client.cell_to_text(cells.get(wid_fid)).strip()
        if cell_wid != wid:
            raise ValueError(f"work_id ({wid!r}) 与 cells[{wid_fid}] ({cell_wid!r}) 不一致")
        bad_cols = [str(fid) for fid in cells if str(fid) not in allowed_fids]
        if bad_cols:
            raise ValueError(f"cells 包含非法或跨平台列：{bad_cols}")
        key = self._key(rid, plat)
        now = time.time()
        with _store_file_lock(self.path, timeout=self._lock_timeout):
            items = self._load_unlocked()
            prev = items.get(key)
            created_at = float(prev.get("created_at") or now) if isinstance(prev, dict) else now
            entry: dict[str, Any] = {
                "record_id": rid,
                "platform": plat,
                "work_id": wid,
                "cells": dict(cells),
                "title": str(title or "").strip(),
                "entry_version": uuid.uuid4().hex,
                "created_at": created_at,
                "updated_at": now,
            }
            items[key] = entry
            self._save_unlocked(items)
        return dict(entry, cells=dict(entry["cells"]))

    def list_all(self) -> list[dict[str, Any]]:
        with _store_file_lock(self.path, timeout=self._lock_timeout):
            items = self._load_unlocked()
            entries = [dict(v, cells=dict(v.get("cells") or {})) for v in items.values()]
        entries.sort(key=lambda e: (float(e.get("created_at") or 0.0), float(e.get("updated_at") or 0.0)))
        return entries

    def count(self) -> int:
        with _store_file_lock(self.path, timeout=self._lock_timeout):
            return len(self._load_unlocked())

    def remove(
        self,
        record_id: str,
        platform: str,
        *,
        expected_version: str | None = None,
        expected_work_id: str | None = None,
    ) -> bool:
        """在锁内重读最新文件，仅当磁盘条目仍匹配 expected_version 与 expected_work_id 时才删除。"""
        key = self._key(record_id, platform)
        with _store_file_lock(self.path, timeout=self._lock_timeout):
            items = self._load_unlocked()
            cur = items.get(key)
            if cur is None:
                return False
            if expected_version is not None and str(cur.get("entry_version") or "") != str(expected_version):
                return False
            if expected_work_id is not None and str(cur.get("work_id") or "").strip() != str(expected_work_id).strip():
                return False
            items.pop(key, None)
            self._save_unlocked(items)
            return True

    def flush_all(
        self,
        write_fn: Callable[[str, dict[str, Any]], Any],
        *,
        read_fn: Callable[[str], dict[str, Any] | None] | None = None,
        cancel_event: threading.Event | None = None,
        global_stop: threading.Event | None = None,
        exclude_keys: set[tuple[str, str]] | list[tuple[str, str]] | tuple[tuple[str, str], ...] | None = None,
        on_item_done: Callable[[dict[str, Any]], None] | None = None,
        on_item_error: Callable[[dict[str, Any], Exception, bool], None] | None = None,
        on_item_conflict: Callable[[dict[str, Any], str], None] | None = None,
    ) -> dict[str, Any]:
        """逐条幂等补写钉钉（绝不重调任何视频上传器），严格版本删除 + 冲突隔离 + 返回值验收。"""
        from . import dws_client

        excluded = {
            (str(r).strip(), str(p).strip().lower())
            for r, p in (exclude_keys or ())
        }
        entries = self.list_all()
        succeeded = 0
        audit_rejected_count = 0
        retryable = 0
        failed = 0
        skipped_excluded = 0
        stopped = False
        done_keys: list[tuple[str, str]] = []
        conflicts: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []

        def _record_error(entry: dict[str, Any], exc: Exception, is_net: bool) -> None:
            nonlocal retryable, failed
            if is_net:
                retryable += 1
            else:
                failed += 1
            errors.append({
                "record_id": entry["record_id"],
                "platform": entry["platform"],
                "retryable": is_net,
                "error": str(exc),
            })
            if on_item_error is not None:
                try:
                    on_item_error(entry, exc, is_net)
                except Exception:
                    pass

        for entry in entries:
            if _is_stopped(cancel_event, global_stop):
                stopped = True
                break
            rid = entry["record_id"]
            plat = entry["platform"]
            entry_wid = str(entry.get("work_id") or "").strip()
            entry_ver = str(entry.get("entry_version") or "")
            cells = dict(entry["cells"])

            if (rid, plat) in excluded:
                skipped_excluded += 1
                continue

            # 1) 写入前只读核验（如提供 read_fn）
            if read_fn is not None:
                try:
                    current_row = read_fn(rid)
                except Exception as exc:  # noqa: BLE001
                    is_net = (
                        dws_client.is_retryable_dws_error(exc)
                        or isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
                    )
                    _record_error(entry, exc, is_net)
                    continue

                if not isinstance(current_row, dict):
                    _record_error(
                        entry,
                        WritebackStoreError(f"补写核验失败：主表中记录 {rid} 已不存在，保留待补写条目交人工核对"),
                        False,
                    )
                    continue

                current_wid = _extract_row_work_id(current_row, plat)
                if current_wid and entry_wid and current_wid != entry_wid:
                    conflicts.append({
                        "record_id": rid,
                        "platform": plat,
                        "expected_work_id": entry_wid,
                        "actual_work_id": current_wid,
                    })
                    if on_item_conflict is not None:
                        try:
                            on_item_conflict(entry, current_wid)
                        except Exception:
                            pass
                    continue

                if entry_wid and current_wid == entry_wid:
                    # P1-B：服务端同 work_id 已是审核驳回态而队列为旧非驳回态 → 绝对禁止降级覆盖！
                    if _is_audit_rejected_cells(current_row.get("cells") or {}, plat) and not _is_audit_rejected_cells(cells, plat):
                        removed = self.remove(
                            rid, plat,
                            expected_version=entry_ver,
                            expected_work_id=entry_wid,
                        )
                        if not removed:
                            conflicts.append({
                                "record_id": rid,
                                "platform": plat,
                                "expected_work_id": entry_wid,
                                "actual_work_id": current_wid,
                                "reason": "concurrent_version_changed",
                            })
                            if on_item_conflict is not None:
                                try:
                                    on_item_conflict(entry, current_wid)
                                except Exception:
                                    pass
                            continue
                        audit_rejected_count += 1
                        succeeded += 1
                        done_keys.append((rid, plat))
                        cb_entry = dict(entry, cells=dict(entry["cells"]))
                        cb_entry["_server_audit_rejected"] = True
                        cb_entry["_server_row"] = dict(current_row, cells=dict(current_row.get("cells") or {}))
                        if on_item_done is not None:
                            try:
                                on_item_done(cb_entry)
                            except Exception:
                                pass
                        continue

                if entry_wid and current_wid == entry_wid and _row_matches_cells(current_row, cells):
                    removed = self.remove(
                        rid, plat,
                        expected_version=entry_ver,
                        expected_work_id=entry_wid,
                    )
                    if not removed:
                        conflicts.append({
                            "record_id": rid,
                            "platform": plat,
                            "expected_work_id": entry_wid,
                            "actual_work_id": current_wid,
                            "reason": "concurrent_version_changed",
                        })
                        if on_item_conflict is not None:
                            try:
                                on_item_conflict(entry, current_wid)
                            except Exception:
                                pass
                        continue
                    succeeded += 1
                    done_keys.append((rid, plat))
                    if on_item_done is not None:
                        try:
                            on_item_done(entry)
                        except Exception:
                            pass
                    continue

            # 2) 执行幂等补写并严格验收返回值
            try:
                res = write_fn(rid, cells)
            except Exception as exc:  # noqa: BLE001
                is_net = (
                    dws_client.is_retryable_dws_error(exc)
                    or isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
                )
                _record_error(entry, exc, is_net)
                continue

            ok_res, why_bad = _validate_writeback_result(res, cells, plat)
            if not ok_res:
                _record_error(entry, WritebackStoreError(why_bad), False)
                continue

            # 3) 若提供 read_fn，写后独立读回必须完整核验 work_id 与全部目标列一致才允许按版本删除
            if read_fn is not None:
                try:
                    after_row = read_fn(rid)
                except Exception as exc:  # noqa: BLE001
                    is_net = (
                        dws_client.is_retryable_dws_error(exc)
                        or isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
                    )
                    _record_error(entry, exc, is_net)
                    continue
                if not isinstance(after_row, dict):
                    _record_error(entry, WritebackStoreError(f"补写后读回不到记录 {rid}"), False)
                    continue
                after_wid = _extract_row_work_id(after_row, plat)
                if entry_wid and after_wid != entry_wid:
                    _record_error(
                        entry,
                        WritebackStoreError(f"补写后读回作品 ID 不一致：期望 {entry_wid}，实际 {after_wid or '(空)'}"),
                        False,
                    )
                    continue
                if not _row_matches_cells(after_row, cells):
                    _record_error(
                        entry,
                        WritebackStoreError(f"补写后读回目标列未全部对齐（recordId={rid}），保留待补写条目"),
                        False,
                    )
                    continue

            removed = self.remove(
                rid, plat,
                expected_version=entry_ver,
                expected_work_id=entry_wid,
            )
            if not removed:
                conflicts.append({
                    "record_id": rid,
                    "platform": plat,
                    "expected_work_id": entry_wid,
                    "actual_work_id": entry_wid,
                    "reason": "concurrent_version_changed",
                })
                if on_item_conflict is not None:
                    try:
                        on_item_conflict(entry, entry_wid)
                    except Exception:
                        pass
                continue
            succeeded += 1
            done_keys.append((rid, plat))
            if on_item_done is not None:
                try:
                    on_item_done(entry)
                except Exception:
                    pass

        return {
            "succeeded": succeeded,
            "audit_rejected_count": audit_rejected_count,
            "retryable": retryable,
            "failed": failed,
            "skipped_excluded": skipped_excluded,
            "conflicts": conflicts,
            "conflict_count": len(conflicts),
            "remaining": self.count(),
            "stopped": stopped,
            "done_keys": done_keys,
            "errors": errors,
        }


class RetryMonitor:
    """通用轮次监控驱动器：统一管理退避计数、进度归零、可中断等待与快照发布。"""

    def __init__(
        self,
        kind: str,
        title: str,
        *,
        total_count: int = 0,
        backoff_delays: tuple[float, ...] = BACKOFF_DELAYS,
        handle: MonitorHandle | None = None,
        hub: MonitorHub | None = None,
        on_status: Callable[[MonitorSnapshot], None] | None = None,
        cancel_event: threading.Event | None = None,
        global_stop: threading.Event | None = None,
        retry_now_event: threading.Event | None = None,
    ) -> None:
        self.handle = handle or MonitorHandle(
            kind=kind,
            title=title,
            backoff_delays=backoff_delays,
            cancel_event=cancel_event,
            retry_now_event=retry_now_event,
            hub=hub,
        )
        self.global_stop = global_stop
        self.on_status = on_status
        self.total_count = int(total_count)
        self.round_no = 0
        self._hub = hub
        if hub is not None and hub.get_handle(self.handle.task_id) is None:
            hub.register(self.handle)

    def emit(
        self,
        phase: str,
        *,
        done_count: int = 0,
        total_count: int | None = None,
        retryable_count: int = 0,
        blocked_count: int = 0,
        countdown_sec: int = 0,
        reason: str = "",
        detail: str = "",
        active: bool | None = None,
        can_retry_now: bool | None = None,
        can_stop: bool | None = None,
    ) -> MonitorSnapshot:
        tot = self.total_count if total_count is None else int(total_count)
        is_terminal = phase in ("done", "stopped", "failed")
        is_active = (not is_terminal) if active is None else bool(active)
        snap = MonitorSnapshot(
            task_id=self.handle.task_id,
            kind=self.handle.kind,
            title=self.handle.title,
            phase=phase,
            round_no=max(1, self.round_no),
            done_count=int(done_count),
            total_count=tot,
            retryable_count=int(retryable_count),
            blocked_count=int(blocked_count),
            countdown_sec=max(0, int(countdown_sec)),
            reason=str(reason or ""),
            detail=str(detail or ""),
            active=is_active,
            can_retry_now=(phase == "waiting") if can_retry_now is None else bool(can_retry_now),
            can_stop=is_active if can_stop is None else bool(can_stop),
        )
        if self._hub is not None:
            if is_active:
                self._hub.update(snap)
            else:
                self._hub.finish(self.handle.task_id, snap)
        if self.on_status is not None:
            try:
                self.on_status(snap)
            except Exception:
                pass
        return snap

    def check_stopped(self) -> None:
        from .lifecycle import stopping as lifecycle_stopping

        if self.handle.is_stopped(self.global_stop) or lifecycle_stopping():
            raise MonitorStopped()

    def record_progress(self) -> None:
        self.handle.record_progress()

    def wait_next_round(
        self,
        *,
        min_delay: float = 0.0,
        made_progress: bool = False,
        done_count: int = 0,
        total_count: int | None = None,
        retryable_count: int = 0,
        blocked_count: int = 0,
        reason: str = "",
        detail: str = "",
        tick_interval: float = 0.25,
    ) -> str:
        delay = max(float(min_delay or 0.0), self.handle.next_backoff_delay(made_progress=made_progress))

        def _on_tick(rem: int) -> None:
            self.emit(
                "waiting",
                done_count=done_count,
                total_count=total_count,
                retryable_count=retryable_count,
                blocked_count=blocked_count,
                countdown_sec=rem,
                reason=reason,
                detail=detail,
                active=True,
                can_retry_now=True,
                can_stop=True,
            )

        res = self.handle.wait_interruptible(
            delay,
            global_stop=self.global_stop,
            tick_cb=_on_tick,
            tick_interval=tick_interval,
        )
        if res == "stopped":
            self.emit(
                "stopped",
                done_count=done_count,
                total_count=total_count,
                retryable_count=retryable_count,
                blocked_count=blocked_count,
                countdown_sec=0,
                reason="已停止监控重试",
                detail=detail,
                active=False,
            )
            raise MonitorStopped()
        return res
