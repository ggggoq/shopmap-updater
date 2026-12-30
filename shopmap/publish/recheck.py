"""光合待核对队列：以钉钉里的状态为准，只查作品、写回结果，不调用上传器。"""
from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timedelta

from .. import dws_client
from ..settings import log_dir
from ..process_state import ProcessState
from . import executor as ex

PF = ex.PLATFORMS["tmall"]
MARKER = re.compile(re.escape(ex._SUBMIT_MARK) + r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) \[([0-9a-f]{16})\]")
RECHECK_INTERVAL_SEC = 30 * 60
RECHECK_STARTUP_DELAY_SEC = 180.0
RECHECK_POST_PUBLISH_DELAY_SEC = 10.0
RECHECK_MIN_GAP_SEC = 60.0
_RECHECK_WORKER_NAME = "光合自动复查"
_BUSY_YIELD_MSG = "前台正在执行发布，本轮光合自动复查自动让路"
TERMINAL_RECHECK_REASONS = (
    "提交后账号、素材、标题或排期已更改，请核对原记录",
    "旧记录缺少立即发布的提交时间，无法排除同名历史作品",
)


def _is_terminal_recheck_note(note: str) -> bool:
    """已明确写回终止态人工核对提示的历史行，不再每轮重复拉单行/写回刷屏。"""
    text = str(note or "")
    return any(reason in text for reason in TERMINAL_RECHECK_REASONS)


def _check_busy(is_busy) -> bool:
    if is_busy is None:
        return False
    try:
        return bool(is_busy())
    except Exception:
        return False


def _is_foreground_busy(is_busy=None) -> bool:
    return ex.is_publishing() or _check_busy(is_busy)


def _log_busy_yield() -> None:
    try:
        now = datetime.now(ex.TZ8)
        with (log_dir() / "光合自动复查.log").open("a", encoding="utf-8") as log:
            print(f"{now:%F %R} {_BUSY_YIELD_MSG}", file=log, flush=True)
    except OSError:
        pass


def pending(row, now):
    if ex._cell(row, PF["workid"]):
        return False
    status, note = ex._cell(row, PF["status"]), ex._cell(row, PF["fail"])
    if status == "需人工处理":
        if not note.startswith(ex._VERIFY_HINT):
            return False
        if _is_terminal_recheck_note(note):
            return False
        return True
    # 若提交后断网/程序退出，最初确认写入的标记仍在；留足上传和首次核验时间。
    mark = MARKER.match(note)
    return bool(status == "发布中" and mark and
                now - _started(mark) >= timedelta(hours=2))


def _started(mark):
    return datetime.strptime(mark[1], "%Y-%m-%d %H:%M").replace(tzinfo=ex.TZ8)


def recheck_row(row, rows):
    rid = row["recordId"]
    original_note = ex._cell(row, PF["fail"])
    if _is_terminal_recheck_note(original_note):
        return "已标记人工核对终止态，本轮跳过"
    cells = row.get("cells") or {}
    # 初筛只拉 3 列（workid/status/fail）；命中待复查行时按行号补拉全列再核对。
    if ex.dws.MAIN_FIELD["标题"] not in cells and ex.dws.MAIN_FIELD["视频路径"] not in cells:
        initial = dws_client.read_records([rid])
        hydrated = next((r for r in initial if r.get("recordId") == rid), None)
        if not hydrated or not pending(hydrated, datetime.now(ex.TZ8)):
            return "行已更改，本轮跳过"
        row.setdefault("cells", {}).update(hydrated.get("cells") or {})
    identity = ex.verification_identity(row)
    original_note = ex._cell(row, PF["fail"])
    if _is_terminal_recheck_note(original_note):
        return "已标记人工核对终止态，本轮跳过"
    mark = MARKER.search(original_note)
    scheduled = ex.dws._cmp_key(ex.dws.row_value(row, "定时发布"))
    title = ex.dws.row_value(row, "标题")
    account = ex.account_for(row, "tmall")
    if mark and mark[2] != identity:
        result = {"reason": "提交后账号、素材、标题或排期已更改，请核对原记录"}
    elif not scheduled and not mark:
        result = {"reason": "旧记录缺少立即发布的提交时间，无法排除同名历史作品"}
    else:
        try:
            result = ex.lookup_by_title(title, scheduled=scheduled, since=_started(mark) if mark else None,
                                        account=account)
        except Exception as exc:
            result = {"reason": f"作品管理暂不可读：{type(exc).__name__}"}

    hit = result.get("hit") if result.get("found") else None
    # 浏览器核对期间可能有人工回填、改排期或另一台电脑完成了核对。
    latest = dws_client.read_records([rid])
    current = next((r for r in latest if r.get("recordId") == rid), None)
    if (not current or not pending(current, datetime.now(ex.TZ8))
            or ex.verification_identity(current) != identity or ex._cell(current, PF["fail"]) != original_note):
        return "行已更改，本轮跳过"
    if hit:
        if any(r.get("recordId") != rid and ex._cell(r, PF["workid"]) == hit.work_id for r in rows):
            result = {"reason": f"候选作品 ID {hit.work_id} 已在其他行，未覆盖"}
        else:
            note = ex.confirmed_tmall(current, hit, True)
            row["cells"].update(current["cells"])
            return f"已确认 {hit.work_id} {note}"
    marker = mark[0] if mark else "历史待核对记录"
    reason = result.get("reason") or "暂无匹配"
    is_terminal = _is_terminal_recheck_note(reason)
    ex.write_platform(
        current,
        "tmall",
        "需人工处理",
        note=ex.pending_note(marker, reason, auto_recheck=not is_terminal),
    )
    if current is not row:
        row.setdefault("cells", {}).update(current.get("cells") or {})
    return f"待复查：{reason}"


def run_once(state=None, *, is_busy=None):
    state = state or ProcessState()
    if state.paused():
        return 0
    if _is_foreground_busy(is_busy):
        _log_busy_yield()
        return 0
    lease = state.recheck_lease()
    if not lease.acquire():
        return 0
    try:
        if state.paused():
            return 0
        if _is_foreground_busy(is_busy):
            _log_busy_yield()
            return 0
        return _run_locked(state, is_busy=is_busy)
    finally:
        lease.release()


def _run_locked(state, *, is_busy=None):
    failures = 0
    with (log_dir() / "光合自动复查.log").open("a", encoding="utf-8") as log:
        now = datetime.now(ex.TZ8)
        if _is_foreground_busy(is_busy):
            print(f"{now:%F %R} {_BUSY_YIELD_MSG}", file=log, flush=True)
            return 0
        try:
            rows = ex.dws.read_rows(field_ids=[PF["workid"], PF["status"], PF["fail"]])
            todo = [r for r in rows if pending(r, now)]
            terminal_skipped = sum(
                1 for r in rows
                if not ex._cell(r, PF["workid"])
                and ex._cell(r, PF["status"]) == "需人工处理"
                and ex._cell(r, PF["fail"]).startswith(ex._VERIFY_HINT)
                and _is_terminal_recheck_note(ex._cell(r, PF["fail"]))
            )
        except Exception as exc:
            print(f"{now:%F %R} 读取待核对队列失败：{exc}", file=log)
            return 1
        skip_suffix = f"（已跳过 {terminal_skipped} 条人工核对终止态记录）" if terminal_skipped else ""
        print(f"{now:%F %R} 待核对 {len(todo)} 条{skip_suffix}", file=log, flush=True)
        for row in todo:
            if state.paused():
                print("已请求完全退出；本轮停止启动下一条复查。", file=log, flush=True)
                break
            if _is_foreground_busy(is_busy):
                print(f"{datetime.now(ex.TZ8):%F %R} {_BUSY_YIELD_MSG}", file=log, flush=True)
                break
            try:
                detail = recheck_row(row, rows)
            except Exception as exc:
                detail = f"本轮未完成，下轮重试：{exc}"
                failures += 1
            print(f"{row['recordId']} {detail}", file=log, flush=True)
    return int(bool(failures))


def recheck_pending(state=None, *, is_busy=None):
    """核对全部待确认的光合记录；遵守暂停标记、前台发布让路与防重入文件锁。"""
    return run_once(state=state, is_busy=is_busy)


def pause_recheck(state=None):
    """设置协作暂停标记；当前正在核对的条目由 run_once 安全收尾，不再调用外部计划任务。"""
    state = state or ProcessState()
    state.pause()


def resume_recheck(state=None):
    """清除暂停标记，恢复应用内每 30 分钟自动复查；正在退出时不会误恢复。"""
    state = state or ProcessState()
    from ..lifecycle import stopping
    if not stopping():
        state.resume()


def ensure_task(*, resume=False, state=None):
    """应用内定时复查入口：不再注册 Windows 计划任务，仅维护暂停/恢复状态。"""
    state = state or ProcessState()
    if state.paused() and not resume:
        return
    if resume:
        resume_recheck(state=state)


def pause_task(state=None):
    """暂停本机光合自动复查（零外部脚本调用）。"""
    pause_recheck(state=state)


class RecheckScheduler:
    """应用内/托盘常驻的光合 30 分钟自动复查调度器（非阻塞、防重入、可节流）。"""

    def __init__(
        self,
        *,
        state=None,
        workers=None,
        runner=None,
        interval_sec: float = RECHECK_INTERVAL_SEC,
        startup_delay_sec: float = RECHECK_STARTUP_DELAY_SEC,
        min_gap_sec: float = RECHECK_MIN_GAP_SEC,
        is_busy=None,
        clock=time.monotonic,
    ):
        self.state = state or ProcessState()
        self.workers = workers
        self.runner = runner or recheck_pending
        self.interval_sec = float(interval_sec)
        self.startup_delay_sec = float(startup_delay_sec)
        self.min_gap_sec = float(min_gap_sec)
        self.is_busy = is_busy
        self._clock = clock
        self._lock = threading.Lock()
        self._running = False
        self._disposed = False
        self._busy_yield_logged = False
        self._last_run_at: float | None = None
        self._next_due_at: float = self._clock() + max(0.0, self.startup_delay_sec)

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def next_due_at(self) -> float:
        with self._lock:
            return self._next_due_at

    def pause(self) -> None:
        pause_recheck(self.state)

    def resume(self) -> None:
        resume_recheck(self.state)

    def dispose(self) -> None:
        with self._lock:
            self._disposed = True

    def trigger_soon(self, delay_sec: float = RECHECK_POST_PUBLISH_DELAY_SEC) -> None:
        """发布完成后按最小节流间隔尽快触发一次复查，不重复并发。"""
        now = self._clock()
        with self._lock:
            if self._disposed:
                return
            earliest = now + max(0.0, float(delay_sec))
            if self._last_run_at is not None:
                earliest = max(earliest, self._last_run_at + self.min_gap_sec)
            if earliest < self._next_due_at:
                self._next_due_at = earliest

    def poll(self) -> bool:
        """由 Tk 主循环定时触发（非阻塞）；到期且未暂停、未忙碌时派发后台复查。"""
        now = self._clock()
        should_log_busy = False
        with self._lock:
            if self._disposed or self._running:
                return False
            if now < self._next_due_at:
                return False
            if self.workers is not None and self.workers.stop.is_set():
                return False
            if _is_foreground_busy(self.is_busy):
                self._next_due_at = now + min(30.0, max(1.0, self.interval_sec))
                if not self._busy_yield_logged:
                    self._busy_yield_logged = True
                    should_log_busy = True
                busy_yield = True
            else:
                busy_yield = False
            if not busy_yield:
                try:
                    if self.state.paused():
                        self._next_due_at = now + min(60.0, max(1.0, self.interval_sec))
                        return False
                except OSError:
                    self._next_due_at = now + min(60.0, max(1.0, self.interval_sec))
                    return False
                self._busy_yield_logged = False
                self._running = True
                self._next_due_at = now + self.interval_sec
        if busy_yield:
            if should_log_busy:
                _log_busy_yield()
            return False

        def _mid_run_busy() -> bool:
            if ex.is_publishing():
                return True
            if self.workers is not None:
                try:
                    if any(name != _RECHECK_WORKER_NAME for name in self.workers.active()):
                        return True
                except Exception:
                    pass
                ignore_ctx = getattr(self.workers, "ignoring_active_name", None)
                if callable(ignore_ctx):
                    with ignore_ctx(_RECHECK_WORKER_NAME):
                        return _check_busy(self.is_busy)
            return _check_busy(self.is_busy)

        def _work() -> None:
            try:
                if self.runner in (recheck_pending, run_once):
                    self.runner(self.state, is_busy=_mid_run_busy)
                else:
                    self.runner(self.state)
            finally:
                with self._lock:
                    self._last_run_at = self._clock()
                    self._running = False

        if self.workers is not None:
            try:
                thread = self.workers.start(_work, name=_RECHECK_WORKER_NAME)
            except Exception:
                with self._lock:
                    self._running = False
                return False
            if thread is None:
                with self._lock:
                    self._running = False
                return False
            return True
        _work()
        return True
