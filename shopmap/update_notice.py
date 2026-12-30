"""左下角版本行和非模态更新提醒。网络请求通过 App 的主线程队列返回。"""
from __future__ import annotations

import atexit
import os
import sys
import threading
import tkinter as tk
from tkinter import ttk

from . import software_update as update
from . import theme as T
from . import ui_mode


def _force_exit(code: int = 0) -> None:
    os._exit(code)


class UpdateNotice:
    def __init__(self, app, footer):
        self.app, self.footer = app, footer
        self.release = self.package = None
        self.state = "idle"
        self.visible = False
        self.background_check = False
        self.error = ""
        self._ready_note = ""
        self.progress = 0
        self.closed = threading.Event()
        app.bind("<Destroy>", lambda e: self.closed.set() if e.widget is app else None, add="+")
        atexit.register(self.clean_staged)

        tk.Frame(footer, bg=T.LINE, height=1).pack(fill="x", padx=4, pady=(9, 5))
        line = tk.Frame(footer, bg=T.CARD, cursor="hand2")
        line.pack(fill="x", padx=4)
        version = tk.Label(line, text=f"当前版本  v{update.CURRENT_VERSION}", bg=T.CARD,
                           fg=T.T2, font=T.f(11.5))
        version.pack(side="left")
        self.status = tk.Button(line, text="检查更新", command=self.toggle, bd=0,
                                highlightthickness=0, bg=T.CARD, fg=T.PRIMARY_D,
                                activebackground=T.PRIMARY_SOFT, font=T.f(11.5), cursor="hand2")
        self.status.pack(side="right")
        for widget in (version, line):
            widget.bind("<Button-1>", lambda _: self.toggle())

        self.card = T.Card(app, pad=14, radius=15, border=T.PRIMARY_LINE, bg=T.CARD, fit_content=True)
        body = self.card.body
        head = tk.Frame(body, bg=T.CARD)
        head.pack(fill="x")
        tk.Label(head, text="↓", fg=T.PRIMARY_D, bg=T.PRIMARY_SOFT, width=2,
                 font=T.f(16, "bold")).pack(side="left")
        tk.Label(head, text="软件更新", fg=T.T2, bg=T.CARD, font=T.f(11)).pack(side="left", padx=7)
        tk.Button(head, text="×", bd=0, bg=T.CARD, fg=T.T3, font=T.f(17),
                  cursor="hand2", command=self.hide).pack(side="right")
        self.title = tk.Label(body, bg=T.CARD, fg=T.TEXT, font=T.f(16, "bold"), anchor="w")
        self.title.pack(fill="x", pady=(7, 2))
        self.info = tk.Label(body, bg=T.CARD, fg=T.T2, font=T.f(12),
                             wraplength=233, anchor="w", justify="left")
        self.info.pack(fill="x")
        self.meter = ttk.Progressbar(body, maximum=100)
        self.actions = tk.Frame(body, bg=T.CARD)
        self.primary = T.Btn(self.actions, "", self.activate, kind="primary", size="sm")
        self.primary.pack(side="left")
        self.later = T.Btn(self.actions, "暂不更新", self.hide, kind="ghost", size="sm")
        self.later.pack(side="left", padx=(7, 0))
        app.bind("<Escape>", lambda _: self.hide() if self.visible else None, add="+")
        if not ui_mode.is_headless():
            app.after(650, self.startup)

    def startup(self):
        if self.state == "idle":
            if update.consume_update_notice():
                self.state = "installed"
                self.visible = True
                self.render()
            else:
                self.check(background=True)

    def position(self):
        if self.visible:
            self.card.place(in_=self.footer, x=4, y=-10,
                            width=268, anchor="sw")
            self.card.lift()

    def hide(self):
        self.visible = False
        self.card.place_forget()
        self.status.focus_set()

    def toggle(self):
        if self.visible:
            self.hide()
        elif self.state in ("idle", "latest", "installed", "error") and not self.release:
            self.check()
        else:
            self.background_check = False
            self.visible = True
            self.render()

    def render(self):
        version = "v" + self.release.version if self.release else ""
        err_status = "检查更新" if (self.background_check and not self.visible) else "重试更新 ›"
        views = {
            "checking": ("检查中…", "正在检查更新", "正在查询最新正式版。", ""),
            "latest": ("已是最新", "已是最新版本", f"当前版本 v{update.CURRENT_VERSION}", "完成"),
            "installed": ("已是最新", f"已更新到 v{update.CURRENT_VERSION}", "更新完成，可以继续使用分发工具。", "完成"),
            "available": ("● 有新版本 ›", f"发现新版本 {version}",
                          (self.release.notes if self.release else "") or "点击即可下载更新。", "立即更新"),
            "download": (f"更新中 {self.progress}%", f"正在更新到 {version}",
                         f"正在下载 {self.progress}% · 可以收起提醒", ""),
            "ready": ("等待安装 ›", "已下载，等待安装",
                      getattr(self, "_ready_note", "") or "请先完成当前任务并保存修改，再点安装重启。", "安装并重启"),
            "error": (err_status, "更新未完成", self.error, "重试"),
        }
        status, title, info, action = views[self.state]
        self.status.configure(text=status)
        if not self.visible:
            return
        self.title.configure(text=title)
        self.info.configure(text=info[:160])
        self.actions.pack_forget()
        self.meter.pack_forget()
        if self.state == "download":
            self.meter.configure(value=self.progress)
            self.meter.pack(fill="x", pady=(10, 0))
        if action:
            self.primary.set_text(action)
            self.actions.pack(fill="x", pady=(10, 0))
            self.later.pack_forget()
            if self.state not in ("latest", "installed"):
                self.later.pack(side="left", padx=(7, 0))
        self.position()

    def clean_staged(self):
        if self.package:
            update.discard_download(self.package)

    def run(self, operation, completed, *, daemon=True):
        def worker():
            from .lifecycle import WorkStopped
            try:
                result = operation()
            except WorkStopped:
                if not self.app.workers.stop.is_set():
                    self.app._ui(lambda: self.failed("更新任务已中断，请稍后重试。"))
                raise
            except Exception as exc:
                self.app._ui(lambda msg=str(exc): self.failed(msg))
            else:
                self.app._ui(lambda: completed(result))
        self.app.workers.start(worker, name="软件更新")

    def failed(self, message):
        self.state, self.error = "error", message or "请检查网络后重试。"
        self.render()

    def check(self, background=False):
        if self.state in ("checking", "download"):
            if not background:
                self.background_check = False
                self.visible = True
                self.render()
            return
        self.state = "checking"
        self.background_check = background
        self.visible = not background
        self.render()
        self.run(update.check_update, self.checked)

    def checked(self, release):
        self.release = release
        self.state = "available" if release else "latest"
        if release and self.background_check:
            self.visible = True
        self.render()

    def activate(self):
        if self.state in ("checking", "download"):
            return
        if self.state in ("latest", "installed"):
            self.hide()
        elif self.package:
            self.install()
        elif not self.release:
            self.check()
        elif self.state in ("available", "error"):
            if not getattr(sys, "frozen", False):
                self.failed("当前从源码运行。请在 Windows 安装版中使用一键更新。")
                return
            self.state, self.progress = "download", 0
            self.render()
            def progress(value):
                from .lifecycle import checkpoint
                checkpoint()
                if self.closed.is_set():
                    raise InterruptedError("应用已关闭")
                self.app._ui(lambda: self.set_progress(value))

            def download():
                self.package = update.download_update(self.release, progress)
                return self.package

            # 窗口关闭后仍让下载线程清理临时文件；校验完成但未安装的附件由退出清理。
            self.run(download, self.downloaded, daemon=False)

    def set_progress(self, value):
        if self.state == "download":
            self.progress = value
            self.render()

    def downloaded(self, path):
        self.package = path
        self.install()

    def install(self):
        a = self.app
        from .owned_process import pending_errors

        def _reject_pending(errors):
            detail = "；".join(errors)[:100]
            self.state = "error"
            self.error = f"后台外部进程清理未确认，暂不可更新重启（请先通过关闭窗口重试后台清理）：{detail}"
            self.visible = True
            self.render()

        pending_cleanup = pending_errors()
        if pending_cleanup:
            _reject_pending(pending_cleanup)
            return

        is_monitor_busy = getattr(a, "is_monitor_busy", None)
        if callable(is_monitor_busy):
            try:
                monitor_busy = bool(is_monitor_busy())
            except Exception:
                monitor_busy = False
        else:
            monitor_busy = False
        if monitor_busy:
            msg = "当前有自动监控重试任务正在运行，请先点击「停止监控」或等待完成后再安装更新。"
            self._ready_note = msg
            self.error = msg
            self.state = "ready"
            self.visible = True
            self.render()
            return
        self._ready_note = ""

        workers = a.workers
        freeze_fn = getattr(workers, "freeze_admission", None)
        unfreeze_fn = getattr(workers, "unfreeze_admission", None)
        froze = False
        if callable(freeze_fn):
            if not freeze_fn():
                self.state = "ready"
                self.render()
                return
            froze = True
        launched = False
        try:
            if (workers.stop.is_set() or workers.active()
                    or a._foot_busy or a.env_step._busy or a.tab_map.running or a.tab_import.running or a.sched_step._busy
                    or a.review_step.saving or a.review_step._loading or a.review_step._changed()
                    or a.tab_publish.running or a.tab_publish._loading or a.grab_current()):
                self.state = "ready"
                self.render()
                return

            # 新工作线程已冻结且所有工作线程确认归零后，紧邻 launch_update() 前做最终清理门禁复查
            pending_cleanup = pending_errors()
            if pending_cleanup:
                _reject_pending(pending_cleanup)
                return

            try:
                update.launch_update(self.release, self.package)
            except Exception as exc:
                self.package = None
                self.failed(str(exc))
                return
            launched = True
            froze = False  # 已进入不可逆更新退出流程，保持准入冻结
            self.package = None  # 临时文件已交给独立安装进程
        finally:
            if not launched and froze and callable(unfreeze_fn):
                unfreeze_fn()

        # 更新助手已启动：保持 Workers 冻结，嵌套 try/finally 确保 dispose 异常仍必执行 destroy，
        # 若 destroy 也失败则走确定性退出兜底钩子，绝不滞留冻结旧进程。
        try:
            if a.close_controller is not None:
                a.close_controller.dispose()
        except Exception:
            pass
        finally:
            try:
                a.destroy()
            except Exception:
                _force_exit(0)
