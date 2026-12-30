"""GUI 工作登记与协作退出。取消只发生在显式安全边界，不中断提交/核对。"""
from __future__ import annotations

from contextlib import contextmanager
import os
import queue
import threading

_local = threading.local()


class WorkStopped(BaseException):
    """内部控制流：不能被业务的 except Exception 当成上传失败重试。"""


def stopping() -> bool:
    event = getattr(_local, "stop", None)
    task_event = getattr(_local, "task_stop", None)
    return bool(
        (event is not None and event.is_set())
        or (task_event is not None and task_event.is_set())
    )


def checkpoint() -> None:
    if stopping():
        raise WorkStopped()


def stop_current_work():
    """仅停止当前工作线程的后续检查点，绝不置位全局 Workers.stop 导致整个应用瘫痪。"""
    task_event = getattr(_local, "task_stop", None)
    if task_event is not None:
        task_event.set()


def is_local_stop() -> bool:
    """当前线程处于单任务局部取消（非全局退出）时返回 True。"""
    global_event = getattr(_local, "stop", None)
    task_event = getattr(_local, "task_stop", None)
    return bool(
        task_event is not None
        and task_event.is_set()
        and not (global_event is not None and global_event.is_set())
    )


def _log_lifecycle(message: str) -> None:
    try:
        from . import runlog
        runlog.record("生命周期", message)
    except Exception:
        pass


def resolve_top_hwnd(app) -> int:
    """获取 Tk 顶层窗口的真实 Win32 HWND（非 Windows 或模拟对象返回 0）。"""
    if os.name != "nt" or not hasattr(app, "winfo_id"):
        return 0
    try:
        raw_id = int(app.winfo_id())
    except Exception:
        return 0
    if not raw_id:
        return 0
    try:
        import ctypes as C
        from ctypes import wintypes as W
        user32 = C.WinDLL("user32", use_last_error=True)
        user32.GetAncestor.argtypes = (W.HWND, W.UINT)
        user32.GetAncestor.restype = W.HWND
        root_hwnd = user32.GetAncestor(raw_id, 2)  # GA_ROOT = 2
        return int(root_hwnd or raw_id)
    except Exception:
        return raw_id


def _win32_bring_to_front(hwnd: int, *, keep_zoomed: bool = False) -> None:
    if os.name != "nt" or not hwnd:
        return
    try:
        import ctypes as C
        from ctypes import wintypes as W
        user32 = C.WinDLL("user32", use_last_error=True)
        user32.ShowWindow.argtypes = (W.HWND, C.c_int)
        user32.ShowWindow.restype = W.BOOL
        user32.SetForegroundWindow.argtypes = (W.HWND,)
        user32.SetForegroundWindow.restype = W.BOOL
        cmd = 5 if keep_zoomed else 9  # SW_SHOW=5, SW_RESTORE=9
        user32.ShowWindow(hwnd, cmd)
        user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


class Workers:
    def __init__(self):
        self.stop = threading.Event()
        self._lock = threading.Lock()
        self._threads = set()
        self._frozen = False
        self._active_ignore = threading.local()

    def freeze_admission(self) -> bool:
        """原子冻结新工作线程准入（用于自更新退出门禁），已处于退出或冻结态返回 False。"""
        with self._lock:
            if self.stop.is_set() or self._frozen:
                return False
            self._frozen = True
            return True

    def unfreeze_admission(self) -> None:
        with self._lock:
            self._frozen = False

    def start(self, target, args=(), *, name=None):
        """登记先于启动；退出门禁与登记共用锁，避免最后一个线程漏算。"""
        def run():
            _local.stop = self.stop
            _local.task_stop = threading.Event()
            try:
                checkpoint()
                target(*args)
            except WorkStopped:
                pass
            finally:
                if hasattr(_local, "stop"):
                    del _local.stop
                if hasattr(_local, "task_stop"):
                    del _local.task_stop
        with self._lock:
            if self.stop.is_set() or self._frozen:
                return None
            # 非 daemon：即使发生非预期 mainloop 结束也不截断当前写回。
            thread = threading.Thread(target=run, name=name or target.__name__, daemon=False)
            self._threads.add(thread)
            try:
                thread.start()
            except BaseException:
                self._threads.remove(thread)
                raise
            return thread

    def request_stop(self):
        with self._lock:
            self.stop.set()

    def active(self):
        local = getattr(self, "_active_ignore", None)
        ignored = getattr(local, "names", None) if local is not None else None
        with self._lock:
            self._threads = {t for t in self._threads if t.is_alive()}
            names = [t.name for t in self._threads]
        if ignored:
            names = [n for n in names if n not in ignored]
        return sorted(names)

    @contextmanager
    def ignoring_active_name(self, name: str):
        local = getattr(self, "_active_ignore", None)
        if local is None:
            local = threading.local()
            self._active_ignore = local
        prev = getattr(local, "names", None)
        nxt = set(prev) if prev else set()
        nxt.add(name)
        local.names = nxt
        try:
            yield
        finally:
            if prev is None:
                try:
                    delattr(local, "names")
                except AttributeError:
                    local.names = None
            else:
                local.names = prev


class CloseController:
    """所有 Tk 调用在主线程；退出暂停与后台清理通过独立线程/队列返回。"""
    def __init__(self, app, instance, *, pause, idle, tray_factory=None, recheck_scheduler=None):
        self.app, self.instance = app, instance
        self.pause, self.idle = pause, idle
        self.recheck_scheduler = recheck_scheduler
        self.workers = app.workers
        self.tray = None
        self.tray_error = ""
        self.dialog = None
        self.exiting = False
        self.paused = False
        self.error = ""
        self._pause_thread = None
        self._results = queue.Queue()
        self._closed = False
        self._topmost_job = None
        self._restore_retry_token = ""
        self._restore_retry_count = 0
        self._restore_retry_counts: dict[str, int] = {}
        self._abandoned_tokens: set[str] = set()
        self._pending_ack_retries: dict[str, int] = {}
        if tray_factory is None:
            from .windows_tray import WindowsTray
            tray_factory = WindowsTray
        try:
            self.tray = tray_factory(self.restore, self.ask_close)
        except Exception as exc:
            self.tray_error = str(exc)
        app.protocol("WM_DELETE_WINDOW", self.ask_close)
        self._timer = app.after(100, self._tick)

    @staticmethod
    def has_pending_cleanup() -> bool:
        from .owned_process import pending_errors
        return bool(pending_errors())

    def _tray_alive(self) -> bool:
        if self.tray is None:
            return False
        return bool(getattr(self.tray, "alive", True))

    def _clear_topmost(self):
        self._topmost_job = None
        if self._closed:
            return
        if hasattr(self.app, "attributes"):
            try:
                self.app.attributes("-topmost", False)
            except Exception:
                pass

    def restore(self):
        if self._closed:
            return
        self.app.deiconify()
        keep_zoomed = False
        if hasattr(self.app, "state"):
            try:
                st = self.app.state()
                if st == "iconic":
                    self.app.state("normal")
                elif st == "zoomed":
                    keep_zoomed = True
            except Exception:
                pass
        hwnd = resolve_top_hwnd(self.app)
        if hwnd:
            _win32_bring_to_front(hwnd, keep_zoomed=keep_zoomed)
        if hasattr(self.app, "attributes"):
            try:
                self.app.attributes("-topmost", True)
                if self._topmost_job is not None and hasattr(self.app, "after_cancel"):
                    try:
                        self.app.after_cancel(self._topmost_job)
                    except Exception:
                        pass
                if hasattr(self.app, "after"):
                    self._topmost_job = self.app.after(120, self._clear_topmost)
            except Exception:
                pass
        try:
            self.app.lift()
        except Exception:
            pass
        try:
            self.app.focus_force()
        except Exception:
            pass
        try:
            if self.dialog is not None and self.dialog.winfo_exists():
                self.dialog.lift()
        except Exception:
            pass
        flush = getattr(self.app, "flush_hidden_notices", None)
        if callable(flush):
            try:
                flush()
            except Exception:
                pass

    def hide(self):
        if self.exiting:
            self.restore()
            return False
        # 托盘不可用或后台托盘线程已退出时保留任务栏窗口；绝不把唯一可操作的窗口藏掉。
        if not self._tray_alive():
            if self.tray is not None:
                init_err = getattr(self.tray, "_init_error", None)
                if init_err and not self.tray_error:
                    self.tray_error = str(init_err)
                try:
                    self.tray.close()
                except Exception:
                    pass
                self.tray = None
                if not self.tray_error:
                    self.tray_error = "托盘后台线程已退出"
            from tkinter import messagebox
            messagebox.showwarning("暂时无法关闭页面",
                                   "托盘入口不可用，窗口会保留。可以最小化后继续任务。\n"
                                   + self.tray_error, parent=self.app)
            return False
        self.app.withdraw()
        return True

    def ask_close(self):
        self.restore()
        if self.exiting:
            self._show_exiting()
            return
        if self.dialog is not None and self.dialog.winfo_exists():
            return
        import tkinter as tk
        from . import theme as T
        m = self.dialog = T.Modal(self.app, 580, 340, title="关闭页面还是完全退出？")
        body = tk.Frame(m.body, bg=T.CARD)
        body.pack(fill="both", expand=True, padx=20, pady=16)
        tk.Label(body, text="关闭页面（默认）：隐藏窗口到托盘，当前任务和本批待执行任务继续，"
                 "程序最小化到托盘后每 30 分钟自动复查光合作品。点托盘或再次打开程序可恢复原进度。\n\n"
                 "完全退出：停止启动后续任务，暂停本机光合自动复查；等当前上传、提交和回写"
                 "安全收尾后退出。已提交到平台的定时发布不会撤销。",
                 bg=T.CARD, fg=T.T2, font=T.f(13), justify="left",
                 wraplength=530).pack(fill="x")
        actions = tk.Frame(body, bg=T.CARD)
        actions.pack(side="bottom", fill="x", pady=10)
        T.Btn(actions, "关闭页面（后台继续）", lambda: self.choose("hide"),
              kind="primary").pack(fill="x", pady=4)
        row = tk.Frame(actions, bg=T.CARD)
        row.pack(fill="x")
        T.Btn(row, "完全退出（停止后台）", lambda: self.choose("exit")).pack(side="left")
        T.Btn(row, "取消", lambda: self.choose("cancel")).pack(side="right")
        m.bind("<Return>", lambda _e: self.choose("hide"))
        # 主题字号是负 px；仍按实际请求高度兜底，避免字体替换/缩放时压掉底部按钮。
        m.update_idletasks()
        m._ch = max(m._ch, m.body.winfo_reqheight() + 2)
        m._mh = m._ch + m._pad * 2
        m.show()
        m.focus_force()

    def choose(self, action):
        if action not in ("hide", "exit", "cancel") or self.exiting:
            return
        if self.dialog is not None:
            self.dialog.close()
            self.dialog = None
        if action == "hide":
            self.hide()
        elif action == "exit":
            self.request_exit()

    def request_exit(self):
        if not self.exiting:
            if self.dialog is not None:
                self.dialog.close()
                self.dialog = None
            self.exiting = True
            self.workers.request_stop()
            self.restore()
            self.app.title("正在退出 · 一键分发工具")
        self._show_exiting()
        self.retry_pause()

    def retry_pause(self):
        if self._pause_thread is not None and self._pause_thread.is_alive():
            return
        self.error = ""
        def run():
            try:
                self.pause()
                from .owned_process import retry_cleanup
                retry_cleanup()
            except Exception as exc:
                self._results.put(str(exc))
            else:
                self._results.put(None)
        self._pause_thread = threading.Thread(target=run, name="暂停光合复查", daemon=False)
        self._pause_thread.start()

    def _show_exiting(self):
        if self.dialog is not None and self.dialog.winfo_exists():
            self.dialog.lift()
            return
        import tkinter as tk
        from . import theme as T
        class ExitModal(T.Modal):
            def close(self):
                # “正在退出”不能被关掉，从而让用户误以为已经退出。
                pass
        self.dialog = ExitModal(self.app, 580, 380, title="正在退出", close_on_mask=False)
        self._exit_text = tk.Label(self.dialog.body, bg=T.CARD, fg=T.T2, font=T.f(13),
                                   wraplength=530, justify="left", anchor="w")
        self._exit_text.pack(fill="both", expand=True, padx=22, pady=18)
        T.Btn(self.dialog.body, "重试后台清理", self.retry_pause).pack(pady=(0, 16))
        self.dialog.show()

    def _flush_pending_acks(self) -> None:
        if not self._pending_ack_retries:
            return
        tokens = list(self._pending_ack_retries.keys())
        ack_many = getattr(self.instance, "ack_restores", None)
        ack_one = getattr(self.instance, "ack_restore", None)
        if callable(ack_many):
            try:
                ack_many(tokens)
                for tok in tokens:
                    self._pending_ack_retries.pop(tok, None)
                return
            except Exception as exc:
                _log_lifecycle(f"补偿 ack_restores 失败：{type(exc).__name__}: {exc}")
                for tok in tokens:
                    tries = self._pending_ack_retries.get(tok, 0) + 1
                    if tries >= 5:
                        self._pending_ack_retries.pop(tok, None)
                    else:
                        self._pending_ack_retries[tok] = tries
                return
        if callable(ack_one):
            for tok in tokens:
                try:
                    ack_one(tok)
                    self._pending_ack_retries.pop(tok, None)
                except Exception as exc:
                    tries = self._pending_ack_retries.get(tok, 0) + 1
                    _log_lifecycle(f"补偿 ack_restore 失败（第 {tries} 次）：{type(exc).__name__}: {exc}")
                    if tries >= 5:
                        self._pending_ack_retries.pop(tok, None)
                    else:
                        self._pending_ack_retries[tok] = tries

    def _handle_restore_signal(self):
        self._flush_pending_acks()
        peek_many = getattr(self.instance, "peek_restore_tokens", None)
        peek_fn = getattr(self.instance, "peek_restore", None)
        if callable(peek_many) or callable(peek_fn):
            raw_tokens: list[str] = []
            try:
                if callable(peek_many):
                    raw_tokens = [str(t) for t in (peek_many() or ()) if t]
                else:
                    tok = str(peek_fn() or "")
                    if tok:
                        raw_tokens = [tok]
            except Exception as exc:
                # 瞬时读写/权限冲突仅记日志并忽略当次，绝不误销毁托盘。
                _log_lifecycle(f"peek_restore 忽略瞬时异常：{type(exc).__name__}: {exc}")
            tokens = [t for t in dict.fromkeys(raw_tokens) if t not in self._abandoned_tokens]
            if not tokens:
                return
            first_token = tokens[0]
            if first_token != self._restore_retry_token:
                self._restore_retry_token = first_token
                self._restore_retry_count = self._restore_retry_counts.get(first_token, 0)
            try:
                self.restore()
            except Exception as exc:
                for tok in tokens:
                    cnt = self._restore_retry_counts.get(tok, 0) + 1
                    self._restore_retry_counts[tok] = cnt
                    if tok == self._restore_retry_token:
                        self._restore_retry_count = cnt
                    _log_lifecycle(
                        f"restore 异常（第 {cnt} 次，保留 token 等待重试）："
                        f"{type(exc).__name__}: {exc}"
                    )
                    if cnt >= 5:
                        # 第 5 次恢复失败记入独立放弃集合，绝不伪装恢复成功写 ACK
                        if len(self._abandoned_tokens) >= 256:
                            self._abandoned_tokens.clear()
                        self._abandoned_tokens.add(tok)
                        self._restore_retry_counts.pop(tok, None)
                        _log_lifecycle(f"restore 连续 5 次失败，放弃 token={tok[:8]}（不写 ACK）")
                return
            self._restore_retry_token = ""
            self._restore_retry_count = 0
            for tok in tokens:
                self._restore_retry_counts.pop(tok, None)
            mark_many = getattr(self.instance, "mark_restores_handled", None)
            mark_fn = getattr(self.instance, "mark_restore_handled", None)
            if callable(mark_many):
                try:
                    mark_many(tokens)
                except Exception as exc:
                    _log_lifecycle(f"mark_restores_handled 失败：{type(exc).__name__}: {exc}")
            elif callable(mark_fn):
                for tok in tokens:
                    try:
                        mark_fn(tok)
                    except Exception as exc:
                        _log_lifecycle(f"mark_restore_handled 失败：{type(exc).__name__}: {exc}")
            ack_many = getattr(self.instance, "ack_restores", None)
            ack = getattr(self.instance, "ack_restore", None)
            if callable(ack_many):
                try:
                    ack_many(tokens)
                except Exception as exc:
                    _log_lifecycle(f"ack_restores 失败（待下一轮补偿）：{type(exc).__name__}: {exc}")
                    for tok in tokens:
                        self._pending_ack_retries[tok] = self._pending_ack_retries.get(tok, 0) + 1
            elif callable(ack):
                for tok in tokens:
                    try:
                        ack(tok)
                    except Exception as exc:
                        _log_lifecycle(f"ack_restore 失败（待下一轮补偿）：{type(exc).__name__}: {exc}")
                        self._pending_ack_retries[tok] = self._pending_ack_retries.get(tok, 0) + 1
            return

        restored = False
        try:
            restored = bool(self.instance.consume_restore())
        except Exception as exc:
            _log_lifecycle(f"consume_restore 忽略瞬时异常：{type(exc).__name__}: {exc}")
        if restored:
            try:
                self.restore()
            except Exception as exc:
                _log_lifecycle(f"restore 异常（事件泵保活）：{type(exc).__name__}: {exc}")
            else:
                ack = getattr(self.instance, "ack_restore", None)
                if callable(ack):
                    try:
                        ack()
                    except Exception as exc:
                        _log_lifecycle(f"ack_restore 失败：{type(exc).__name__}: {exc}")

    def _tick(self):
        if self._closed:
            return
        reschedule = True
        try:
            self._handle_restore_signal()
            if self.tray is not None:
                if not self._tray_alive():
                    init_err = getattr(self.tray, "_init_error", None)
                    if init_err and not self.tray_error:
                        self.tray_error = str(init_err)
                    self.tray_error = self.tray_error or "托盘后台线程已退出"
                    _log_lifecycle("检测到托盘后台线程或图标失效，自动恢复主窗口可见")
                    try:
                        self.tray.close()
                    except Exception:
                        pass
                    self.tray = None
                    try:
                        self.restore()
                    except Exception as exc:
                        _log_lifecycle(f"托盘回退恢复窗口异常：{type(exc).__name__}: {exc}")
                else:
                    try:
                        poll_fn = getattr(self.tray, "poll", None) or getattr(self.tray, "pump", None)
                        if poll_fn is not None:
                            poll_fn()
                    except Exception as exc:
                        self.tray_error = str(exc)
                        _log_lifecycle(f"托盘轮询异常，已回退可见窗口：{type(exc).__name__}: {exc}")
                        try:
                            self.tray.close()
                        except Exception:
                            pass
                        self.tray = None
                        try:
                            self.restore()
                        except Exception as rest_exc:
                            _log_lifecycle(f"托盘回退恢复窗口异常：{type(rest_exc).__name__}: {rest_exc}")
            if not self.exiting and self.recheck_scheduler is not None:
                try:
                    self.recheck_scheduler.poll()
                except Exception:
                    pass
            if self.exiting:
                try:
                    while True:
                        result = self._results.get_nowait()
                        self.paused = result is None
                        self.error = result or ""
                except queue.Empty:
                    pass
                active = self.workers.active()
                external_idle = False
                if self.paused:
                    try:
                        external_idle = self.idle()
                    except Exception as exc:
                        self.error = str(exc)
                from .owned_process import pending_errors
                process_errors = pending_errors()
                if process_errors:
                    self.error = "；".join(process_errors)
                status = "正在退出：停止启动后续任务，等待当前操作及回写安全收尾。"
                if active:
                    status += f"\n本机仍有 {len(active)} 个操作：{'、'.join(active[:4])}"
                    if len(active) > 4:
                        status += "等"
                if not self.paused or not external_idle:
                    status += "\n正在暂停并等待光合后台复查。"
                if self.error:
                    status += "\n后台清理未完成，请重试：" + self.error[:240]
                self._exit_text.configure(text=status)
                if hasattr(self.app, "foot"):
                    self.app.foot.set("正在退出 · 等待当前操作安全收尾")
                if self.paused and external_idle and not active and not self.error:
                    # 工作线程已终止；其最后的 Tk 队列消息有机会先显示并落地。
                    if self._pause_thread is None or not self._pause_thread.is_alive():
                        try:
                            notice = getattr(self.app, "update_notice", None)
                            if notice is not None:
                                notice.clean_staged()
                        except Exception as exc:
                            self.error = f"更新临时文件清理失败：{exc}"
                            return
                        reschedule = False
                        self.dispose()
                        self.app.destroy()
                        return
        except Exception as exc:
            _log_lifecycle(f"_tick 捕获未预期异常，事件泵继续保活：{type(exc).__name__}: {exc}")
        finally:
            if reschedule and not self._closed:
                try:
                    self._timer = self.app.after(100, self._tick)
                except Exception:
                    self._timer = None

    def dispose(self):
        self._closed = True
        if self.recheck_scheduler is not None:
            self.recheck_scheduler.dispose()
        if self._topmost_job is not None:
            if hasattr(self.app, "after_cancel"):
                try:
                    self.app.after_cancel(self._topmost_job)
                except Exception:
                    pass
            self._topmost_job = None
        if self._timer is not None:
            if hasattr(self.app, "after_cancel"):
                try:
                    self.app.after_cancel(self._timer)
                except Exception:
                    pass
            self._timer = None
        if self.tray is not None:
            self.tray.close()
            self.tray = None
