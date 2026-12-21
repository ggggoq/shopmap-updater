"""GUI 工作登记与协作退出。取消只发生在显式安全边界，不中断提交/核对。"""
from __future__ import annotations

import queue
import threading

_local = threading.local()


class WorkStopped(BaseException):
    """内部控制流：不能被业务的 except Exception 当成上传失败重试。"""


def stopping() -> bool:
    event = getattr(_local, "stop", None)
    return bool(event is not None and event.is_set())


def checkpoint() -> None:
    if stopping():
        raise WorkStopped()


def stop_current_work():
    event = getattr(_local, "stop", None)
    if event is not None:
        event.set()


class Workers:
    def __init__(self):
        self.stop = threading.Event()
        self._lock = threading.Lock()
        self._threads = set()

    def start(self, target, args=(), *, name=None):
        """登记先于启动；退出门禁与登记共用锁，避免最后一个线程漏算。"""
        def run():
            _local.stop = self.stop
            try:
                checkpoint()
                target(*args)
            except WorkStopped:
                pass
            finally:
                del _local.stop
        with self._lock:
            if self.stop.is_set():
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
        with self._lock:
            self._threads = {t for t in self._threads if t.is_alive()}
            return sorted(t.name for t in self._threads)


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
        if tray_factory is None:
            from .windows_tray import WindowsTray
            tray_factory = WindowsTray
        try:
            self.tray = tray_factory(self.restore, self.ask_close)
        except Exception as exc:
            self.tray_error = str(exc)
        app.protocol("WM_DELETE_WINDOW", self.ask_close)
        self._timer = app.after(100, self._tick)

    def restore(self):
        if self._closed:
            return
        self.app.deiconify()
        self.app.lift()
        self.app.focus_force()
        if self.dialog is not None and self.dialog.winfo_exists():
            self.dialog.lift()

    def hide(self):
        if self.exiting:
            self.restore()
            return False
        # 托盘不可用时保留任务栏窗口；绝不把唯一可操作的窗口藏掉。
        if self.tray is None:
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

    def _tick(self):
        if self._closed:
            return
        try:
            if self.instance.consume_restore():
                self.restore()
            if self.tray is not None:
                self.tray.pump()
        except Exception as exc:
            self.tray_error = str(exc)
            if self.tray is not None:
                self.tray.close()
                self.tray = None
            self.restore()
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
                        self._timer = self.app.after(100, self._tick)
                        return
                    self.dispose()
                    self.app.destroy()
                    return
        self._timer = self.app.after(100, self._tick)

    def dispose(self):
        self._closed = True
        if self.recheck_scheduler is not None:
            self.recheck_scheduler.dispose()
        if self._timer is not None:
            self.app.after_cancel(self._timer)
            self._timer = None
        if self.tray is not None:
            self.tray.close()
            self.tray = None
