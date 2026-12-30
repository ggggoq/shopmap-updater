# -*- coding: utf-8 -*-
"""主窗口：左栏 + 页头 + 113px 大步骤条 + 逐步向导（第 1~7 步）。

结构对着 ui_demo/demo_v2_wizard.html 写：
- 左栏 212，5 个导航项（首页 / ① / ② / 检查内容 / ③）
- 主区 padding 上 14、左右 22；底部 30px 状态条
- 步骤条 7 格，每格 圆 + 步骤名 + 状态行；点格子可跳
- 下面永远只显示当前步那一张卡片
"""
from __future__ import annotations

import queue
import os
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog
from typing import Callable

from . import diag, env_check, runlog
from . import theme as T
from . import ui_mode as ui
from .update_notice import UpdateNotice
from .gui import MapStep
from .importer_gui import ImportStep, SchedStep
from .publish_gui import PublishPanel
from .review_gui import ReviewStep
from .lifecycle import Workers, checkpoint
from .retry_monitor import MonitorHub, MonitorSnapshot

NAV = [("home", "首页", "⌂", None), ("map", "商品对照表", "①", 2),
       ("import", "素材导入", "②", 3), ("review", "检查内容", "✎", 5),
       ("publish", "发布执行", "③", None)]

STEPS = ["确认环境", "更新对照表", "导入素材", "定日期和条数",
         "检查标题正文", "核对发布内容", "点发布"]
NAV_OF_STEP = {1: "home", 2: "map", 3: "import", 4: "import", 5: "review",
               6: "publish", 7: "publish"}

ENV_NAMES = [
    ("钉钉登录", "钉钉登录", "已登录 · 馋嘴狗旗舰店"),
    ("浏览器 Chromium", "浏览器", "已安装 · 驱动正常"),
    ("dws 命令", "dws shim", "已就绪"),
    ("抖店登录态", "抖店登录态", "已登录"),
    ("光合登录文件", "光合登录文件", "存在"),
    ("光合登录态", None, "待检查"),
    ("mpau 上传器", "mpau", "已就绪"),
    ("ffmpeg", "ffmpeg", "已就绪 · 视频压缩可用"),
]


class Rail(tk.Frame):
    """左侧 212px 导航栏。"""

    def __init__(self, master, on_click: Callable[[str], None], **kw):
        super().__init__(master, bg=T.CARD, width=212, highlightthickness=0, bd=0, **kw)
        self.pack_propagate(False)
        self._on_click = on_click
        self._active = "home"
        self._badges: dict[int, tk.Label] = {}

        brand = tk.Frame(self, bg=T.CARD)
        brand.pack(fill="x", padx=6, pady=(18, 16))
        logo = tk.Canvas(brand, width=38, height=38, bg=T.CARD, highlightthickness=0, bd=0)
        logo.pack(side="left", padx=(6, 10))
        self._logo(logo)
        names = tk.Frame(brand, bg=T.CARD)
        names.pack(side="left")
        tk.Label(names, text="馋嘴狗", bg=T.CARD, fg=T.TEXT, font=T.f(15, "bold")
                 ).pack(anchor="w")
        tk.Label(names, text="一键分发工具", bg=T.CARD, fg=T.T4, font=T.f(11.5)
                 ).pack(anchor="w", pady=(2, 0))

        nav = tk.Frame(self, bg=T.CARD)
        nav.pack(fill="x", padx=12)
        self._nav: dict[str, tuple] = {}
        for key, label, icon, badge in NAV:
            self._nav_item(nav, key, label, icon, badge)

        foot = tk.Frame(self, bg=T.CARD)
        self.footer = foot
        foot.pack(side="bottom", fill="x", padx=8, pady=(0, 12))
        tk.Frame(foot, bg="#F2F3F8", height=1).pack(fill="x", pady=(0, 8))
        tk.Label(foot, text="环境状态", bg=T.CARD, fg=T.T4, font=T.f(11)
                 ).pack(anchor="w", padx=4, pady=(4, 5))
        self.env_rows: dict[str, tk.Label] = {}
        for k, txt in (("core", "钉钉 / 浏览器 / dws 就绪"),
                       ("shop", "抖店已登录"), ("tmall", "光合登录态待检查")):
            row = tk.Frame(foot, bg=T.CARD)
            row.pack(fill="x", padx=4, pady=1)
            dot = tk.Canvas(row, width=7, height=7, bg=T.CARD, highlightthickness=0, bd=0)
            dot.pack(side="left", padx=(0, 6))
            dot.create_oval(0, 0, 7, 7, fill=T.ORANGE if k == "tmall" else T.GREEN,
                            outline="")
            lbl = tk.Label(row, text=txt, bg=T.CARD, fg=T.T2, font=T.f(11.5))
            lbl.pack(side="left")
            self.env_rows[k] = lbl
            row._dot = dot  # type: ignore[attr-defined]

    def _logo(self, cv: tk.Canvas):
        # CSS 是橙色渐变：Canvas 用逐行插值近似
        import math
        for i in range(38):
            t = i / 37
            c = T._mix("#FF9A4D", "#FF6A00", t)
            cv.create_line(0, i, 38, i, fill=c)
        cv.create_text(19, 19, text="馋", fill="#FFFFFF", font=T.f(16, "bold"))
        # 圆角遮罩做不出来，四角补白以接近圆角观感
        for xy in ((0, 0), (33, 0), (0, 33), (33, 33)):
            cv.create_rectangle(xy[0], xy[1], xy[0] + 5, xy[1] + 5, fill=T.CARD, outline=T.CARD)

    def _nav_item(self, parent, key, label, icon, badge):
        row = tk.Canvas(parent, bg=T.CARD, highlightthickness=0, bd=0, height=44)
        row.pack(fill="x", pady=(0, 3))
        state = {"on": False}

        def draw(_e=None):
            row.delete("all")
            w, h = row.winfo_width(), row.winfo_height()
            if w < 10:
                return
            on = state["on"]
            if on:
                T.round_rect(row, 0, 0, w, h, 12, fill=T.PRIMARY, outline=T.PRIMARY)
            T.round_rect(row, 10, (h - 26) / 2, 36, (h - 26) / 2 + 26, 9,
                         fill="rgba" and ("#FFFFFF" if False else
                                          ("#8B7BEE" if on else "#F2F3F8")),
                         outline="")
            row.create_text(23, h / 2, text=icon, fill="#FFFFFF" if on else "#6B7280",
                            font=T.f(13, "bold"))
            row.create_text(46, h / 2, text=label, anchor="w",
                            fill="#FFFFFF" if on else T.T2,
                            font=T.f(13, "bold" if on else ""))
            if key in self._badges:
                pass

        row.bind("<Configure>", draw)
        row.bind("<Button-1>", lambda e: self._on_click(key))
        row.configure(cursor="hand2")
        self._nav[key] = (row, draw, state)
        if badge:
            b = tk.Label(parent, text="待做", bg="#FFF1E4", fg="#C2610A",
                         font=T.f(10, "bold"), padx=6, pady=0)
            b.place(in_=row, relx=1.0, rely=0.5, anchor="e", x=-10)
            self._badges[badge] = b
        return row

    def select(self, key: str) -> None:
        self._active = key
        for k, (row, draw, state) in self._nav.items():
            state["on"] = (k == key)
            draw()

    def set_badge(self, step: int, done: bool, skip: bool) -> None:
        b = self._badges.get(step)
        if b is None:
            return
        if skip:
            b.configure(text="已跳过", bg="#F2F3F8", fg=T.T3)
        elif done:
            b.configure(text="已完成", bg=T.GREEN_SOFT, fg="#12795A")
        else:
            b.configure(text="待做", bg="#FFF1E4", fg="#C2610A")

    def set_env(self, key: str, text: str, ok: bool) -> None:
        lbl = self.env_rows.get(key)
        if lbl is None:
            return
        lbl.configure(text=text)
        try:
            row = lbl.master
            dot = getattr(row, "_dot", None)
            if dot is not None:
                dot.delete("all")
                dot.create_oval(0, 0, 7, 7, fill=T.GREEN if ok else T.ORANGE, outline="")
        except Exception:
            pass


class StatusBar(tk.Frame):
    """底部 30px：进度条 130×4 + 文案。"""

    def __init__(self, master, **kw):
        super().__init__(master, bg=T.CARD, height=30)
        self.grid_propagate(False)
        self.pack_propagate(False)
        tk.Frame(self, bg=T.LINE, height=1).place(x=0, y=0, relwidth=1)
        self.bar = tk.Canvas(self, bg=T.CARD, width=130, height=4, highlightthickness=0, bd=0)
        self.bar.place(x=22, rely=0.5, anchor="w")
        self.bar.create_rectangle(0, 0, 130, 4, fill="#EEF0F6", outline="")
        self._fill = self.bar.create_rectangle(0, 0, 0, 4, fill=T.PRIMARY, outline="")
        self.text = tk.Label(self, text="就绪", bg=T.CARD, fg=T.T4, font=T.f(11.5), anchor="w")
        self.text.place(x=162, relwidth=1.0, width=-180, rely=0.5, anchor="w")

    def set(self, text: str, pct: int | None = None):
        self.text.configure(text=text, fg=T.GREEN if pct == 100 else T.T4)
        w = int(130 * max(0, min(100, pct or 0)) / 100)
        try:
            self.bar.coords(self._fill, 0, 0, w, 4)
        except Exception:
            pass


class MonitorBanner(tk.Frame):
    """全局顶部可折叠「自动监控状态条」（严格 Tk 主线程刷新 + 空闲 0px 隐藏）。"""

    # phase -> (bg, border, dot_and_bar, title_fg, detail_fg)
    PALETTE = {
        "waiting": ("#FFF7E6", "#F5C77E", "#D97706", "#7C3A06", "#9A520A"),
        "reconciling": ("#FFF7E6", "#F5C77E", "#D97706", "#7C3A06", "#9A520A"),
        "writeback": ("#EEF4FF", "#B9D1FF", "#2563EB", "#1E3A8A", "#2B4C9B"),
        "running": ("#EEF4FF", "#B9D1FF", "#2563EB", "#1E3A8A", "#2B4C9B"),
        "paused_login": ("#FEF2F2", "#FCA5A5", "#DC2626", "#7F1D1D", "#991B1B"),
        "failed": ("#FEF2F2", "#FCA5A5", "#DC2626", "#7F1D1D", "#991B1B"),
        "done": ("#ECFDF5", "#86EFAC", "#059669", "#065F46", "#047857"),
        "stopped": ("#F3F4F6", "#D1D5DB", "#6B7280", "#374151", "#4B5563"),
    }

    PHASE_LABELS = {
        "waiting": "等待自动重试",
        "reconciling": "正在对账核查",
        "writeback": "正在补写钉钉",
        "running": "自动监控重试中",
        "paused_login": "登录失效已暂停",
        "failed": "自动监控失败",
        "done": "自动监控已完成",
        "stopped": "已停止监控",
    }

    def __init__(
        self,
        master,
        hub: MonitorHub,
        *,
        on_visibility_change: Callable[[bool], None] | None = None,
        on_snapshot_ui: Callable[[MonitorSnapshot], None] | None = None,
        ui_dispatch: Callable[[Callable[[], None]], None] | None = None,
    ) -> None:
        bg, border, dot_c, title_fg, detail_fg = self.PALETTE["waiting"]
        super().__init__(
            master,
            bg=bg,
            highlightthickness=1,
            highlightbackground=border,
            bd=0,
        )
        self.hub = hub
        self._on_visibility_change = on_visibility_change
        self._on_snapshot_ui = on_snapshot_ui
        self._ui_dispatch = ui_dispatch
        self._lock = threading.Lock()
        self._pending_snap: MonitorSnapshot | None = None
        self._dirty = False
        self._refresh_scheduled = False
        self._poll_job: str | None = None
        self._destroyed = False
        self._visible = False
        self._current_snap: MonitorSnapshot | None = None
        self._bound_task_id: str = ""
        self._dismissed_key: tuple | None = None
        self._pct = 0.0
        self._bar_color = dot_c
        self._bg_color = bg

        self._row = tk.Frame(self, bg=bg)
        self._row.pack(fill="x", padx=14, pady=(8, 4))

        self._left = tk.Frame(self._row, bg=bg)
        self._left.pack(side="left", fill="x", expand=True)

        self._title_row = tk.Frame(self._left, bg=bg)
        self._title_row.pack(fill="x")
        self.dot_lbl = tk.Label(self._title_row, text="●", bg=bg, fg=dot_c, font=T.f(11, "bold"))
        self.dot_lbl.pack(side="left", padx=(0, 6))
        self.title_lbl = tk.Label(
            self._title_row, text="", bg=bg, fg=title_fg, font=T.f(12.5, "bold"), anchor="w",
        )
        self.title_lbl.pack(side="left", fill="x", expand=True)

        self.detail_lbl = tk.Label(
            self._left, text="", bg=bg, fg=detail_fg, font=T.f(11.5),
            anchor="w", justify="left", wraplength=720,
        )
        self.detail_lbl.pack(fill="x", pady=(2, 0))

        self._actions = tk.Frame(self._row, bg=bg)
        self._actions.pack(side="right", padx=(12, 0))

        self.btn_retry = T.Btn(self._actions, "立即重试", self._on_retry_now, kind="primary", size="sm", bg=bg)
        self.btn_stop = T.Btn(self._actions, "停止监控", self._on_stop, kind="default", size="sm", bg=bg)
        self.btn_close = T.Btn(self._actions, "关闭", self._on_close, kind="ghost", size="sm", bg=bg)

        self.pbar = tk.Canvas(self, height=4, bg=bg, highlightthickness=0, bd=0)
        self.pbar.pack(fill="x", padx=14, pady=(2, 8))
        self.pbar.bind("<Configure>", lambda _e: self._draw_pbar())

        self._unsub = self.hub.subscribe(self._on_snapshot)
        self.bind("<Destroy>", self._on_destroy_event, add="+")
        self._arm_dirty_poll()

    def _arm_dirty_poll(self) -> None:
        if self._destroyed:
            return
        try:
            if self.winfo_exists():
                self._poll_job = self.after(30, self._poll_dirty)
        except (tk.TclError, RuntimeError):
            self._poll_job = None

    def _poll_dirty(self) -> None:
        self._poll_job = None
        if self._destroyed:
            return
        try:
            if not self.winfo_exists():
                return
        except (tk.TclError, RuntimeError):
            return
        need_schedule = False
        with self._lock:
            if self._dirty and not self._refresh_scheduled:
                self._refresh_scheduled = True
                need_schedule = True
        if need_schedule:
            try:
                self.after(0, self._refresh_monitor_banner)
            except (tk.TclError, RuntimeError):
                with self._lock:
                    self._refresh_scheduled = False
        self._arm_dirty_poll()

    def _on_destroy_event(self, event) -> None:
        if event.widget is self:
            self.unsubscribe()

    def unsubscribe(self) -> None:
        with self._lock:
            self._destroyed = True
            self._dirty = False
            self._refresh_scheduled = False
            unsub = self._unsub
            self._unsub = None
            job = self._poll_job
            self._poll_job = None
        if job is not None and threading.current_thread() is threading.main_thread():
            try:
                self.after_cancel(job)
            except Exception:
                pass
        if callable(unsub):
            try:
                unsub()
            except Exception:
                pass

    def _on_snapshot(self, snap: MonitorSnapshot) -> None:
        on_main = threading.current_thread() is threading.main_thread()
        schedule_main = False
        dispatch_ui = False
        with self._lock:
            if self._destroyed:
                return
            self._pending_snap = snap
            self._dirty = True
            if on_main:
                if not self._refresh_scheduled:
                    self._refresh_scheduled = True
                    schedule_main = True
            elif callable(self._ui_dispatch) and not self._refresh_scheduled:
                self._refresh_scheduled = True
                dispatch_ui = True
        if schedule_main:
            try:
                if self.winfo_exists():
                    self.after(0, self._refresh_monitor_banner)
                    return
            except (tk.TclError, RuntimeError):
                pass
            with self._lock:
                self._refresh_scheduled = False
        elif dispatch_ui:
            try:
                self._ui_dispatch(self._schedule_from_main)
            except Exception:
                with self._lock:
                    self._refresh_scheduled = False

    def _schedule_from_main(self) -> None:
        if self._destroyed:
            with self._lock:
                self._refresh_scheduled = False
            return
        try:
            if self.winfo_exists():
                self.after(0, self._refresh_monitor_banner)
                return
        except (tk.TclError, RuntimeError):
            pass
        with self._lock:
            self._refresh_scheduled = False

    def _refresh_monitor_banner(self) -> None:
        with self._lock:
            self._refresh_scheduled = False
            if self._destroyed:
                return
            self._pending_snap = None
            self._dirty = False
        try:
            if not self.winfo_exists():
                return
        except (tk.TclError, RuntimeError):
            return
        # P2-2：始终从 MonitorHub 拉取权威快照（活跃任务永远优先于历史终态，防止旧终态覆盖新活跃任务）
        snap = self.hub.current_snapshot()
        self.apply_snapshot(snap)
        # 若绘制期间又有更新快照到达，立即续派主线程刷新，确保绝不丢失最后一帧
        requeue = False
        with self._lock:
            if not self._destroyed and self._dirty and not self._refresh_scheduled:
                self._refresh_scheduled = True
                requeue = True
        if requeue:
            try:
                if self.winfo_exists():
                    self.after(0, self._refresh_monitor_banner)
            except (tk.TclError, RuntimeError):
                with self._lock:
                    self._refresh_scheduled = False

    @staticmethod
    def should_show(snap: MonitorSnapshot | None) -> bool:
        if snap is None:
            return False
        if snap.phase in ("waiting", "reconciling", "writeback", "paused_login", "failed", "stopped"):
            return True
        if snap.round_no >= 2 or snap.blocked_count > 0:
            return True
        return False

    def _set_visible(self, visible: bool) -> None:
        if visible == self._visible:
            return
        self._visible = visible
        if visible:
            if callable(self._on_visibility_change):
                try:
                    self._on_visibility_change(True)
                except Exception:
                    pass
            self.pack(fill="x", pady=(0, 10))
        else:
            self.pack_forget()
            if callable(self._on_visibility_change):
                try:
                    self._on_visibility_change(False)
                except Exception:
                    pass

    def _apply_palette(self, phase: str) -> None:
        bg, border, dot_c, title_fg, detail_fg = self.PALETTE.get(phase, self.PALETTE["waiting"])
        self._bar_color = dot_c
        self._bg_color = bg
        self.configure(bg=bg, highlightbackground=border)
        for frame in (self._row, self._left, self._title_row, self._actions):
            frame.configure(bg=bg)
        self.dot_lbl.configure(bg=bg, fg=dot_c)
        self.title_lbl.configure(bg=bg, fg=title_fg)
        self.detail_lbl.configure(bg=bg, fg=detail_fg)
        self.pbar.configure(bg=bg)
        for btn in (self.btn_retry, self.btn_stop, self.btn_close):
            btn._bg = bg
            btn.configure(bg=bg)
            btn._draw()

    def _draw_pbar(self) -> None:
        if not T._alive(self.pbar):
            return
        try:
            self.pbar.delete("all")
            w = self.pbar.winfo_width()
            if w < 4:
                return
            T.round_rect(self.pbar, 0, 0, w, 4, 2, fill="#E5E7EB", outline="")
            if self._pct > 0:
                fill_w = max(4, int(w * self._pct / 100.0))
                T.round_rect(self.pbar, 0, 0, fill_w, 4, 2, fill=self._bar_color, outline="")
        except tk.TclError:
            return

    def apply_snapshot(self, snap: MonitorSnapshot | None) -> None:
        self._current_snap = snap
        self._bound_task_id = snap.task_id if snap is not None else ""
        if snap is not None and callable(self._on_snapshot_ui):
            try:
                self._on_snapshot_ui(snap)
            except Exception:
                pass
        if snap is None or not self.should_show(snap):
            self._set_visible(False)
            return
        snap_key = (snap.task_id, snap.phase, snap.round_no)
        if snap.active:
            self._dismissed_key = None
        elif self._dismissed_key == snap_key:
            self._set_visible(False)
            return

        self._apply_palette(snap.phase)
        phase_text = self.PHASE_LABELS.get(snap.phase, snap.phase)
        title_parts = [snap.title or "自动监控", phase_text, f"第 {max(1, snap.round_no)} 轮"]
        if snap.total_count > 0:
            title_parts.append(f"已完成 {snap.done_count}/{snap.total_count}")
        elif snap.done_count > 0:
            title_parts.append(f"已完成 {snap.done_count}")
        if snap.retryable_count > 0:
            title_parts.append(f"待重试 {snap.retryable_count} 条")
        if snap.blocked_count > 0:
            title_parts.append(f"阻断/暂停 {snap.blocked_count} 条")
        self.title_lbl.configure(text=" · ".join(title_parts))

        detail_parts = []
        if snap.reason:
            detail_parts.append(snap.reason)
        if snap.detail and snap.detail != snap.reason:
            detail_parts.append(snap.detail)
        if snap.phase == "waiting" and snap.countdown_sec > 0:
            detail_parts.append(f"{snap.countdown_sec} 秒后自动重试")
        self.detail_lbl.configure(text=" · ".join(detail_parts) if detail_parts else "正在监控状态变化…")

        if snap.total_count > 0:
            self._pct = max(0.0, min(100.0, (snap.done_count + snap.blocked_count) * 100.0 / snap.total_count))
        elif snap.phase == "done":
            self._pct = 100.0
        else:
            self._pct = 15.0 if snap.active else 0.0
        self._draw_pbar()

        for b in (self.btn_retry, self.btn_stop, self.btn_close):
            b.pack_forget()
        can_retry = bool(snap.active and (snap.can_retry_now or snap.phase in ("waiting", "reconciling")))
        can_stop = bool(snap.active and snap.can_stop)
        can_close = not snap.active
        if can_retry:
            self.btn_retry.state(["!disabled"])
            self.btn_retry.pack(side="left", padx=(0, 6))
        else:
            self.btn_retry.state(["disabled"])
        if can_stop:
            self.btn_stop.state(["!disabled"])
            self.btn_stop.pack(side="left", padx=(0, 6))
        else:
            self.btn_stop.state(["disabled"])
        if can_close:
            self.btn_close.state(["!disabled"])
            self.btn_close.pack(side="left")
        else:
            self.btn_close.state(["disabled"])

        self._set_visible(True)

    def _on_retry_now(self) -> None:
        tid = self._bound_task_id
        if not tid or not self.hub.request_retry_now(tid):
            self._refresh_monitor_banner()

    def _on_stop(self) -> None:
        tid = self._bound_task_id
        if not tid or not self.hub.request_stop(tid):
            self._refresh_monitor_banner()

    def _on_close(self) -> None:
        snap = self._current_snap
        if snap is not None and not snap.active:
            self._dismissed_key = (snap.task_id, snap.phase, snap.round_no)
        self._set_visible(False)


class EnvStep:
    """第 1 步 · 确认环境。"""

    def __init__(self, app: "App"):
        self.app = app
        self.card = T.Card(app.stage, pad=0, shadow=False)
        head, act = T.panel_head(
            self.card.body, "第 1 步", "确认环境",
            "钉钉、浏览器、dws、抖店、光合登录态 —— 有一项没过，后面发布一定失败")
        T.Btn(act, "重新自检", self.recheck).pack(side="left", padx=(0, 8))
        # 新机器上最常见的两个卡点，直接放标题行，不用去卡片里找按钮
        T.Btn(act, "登录抖店（扫码）", self.login_douyin).pack(side="left", padx=(0, 8))
        self.btn_next = T.Btn(act, "环境没问题，下一步 →", self.next_step, kind="primary")
        self.btn_next.pack(side="left")

        body = tk.Frame(self.card.body, bg=T.CARD)
        body.pack(fill="both", expand=True)
        wrap = tk.Frame(body, bg=T.CARD)
        wrap.pack(fill="x", padx=16, pady=(14, 10))
        side = tk.Frame(wrap, bg=T.CARD, width=268)
        side.pack(side="right", fill="y", padx=(12, 0))
        side.pack_propagate(False)

        self.list_box = tk.Frame(wrap, bg=T.CARD)
        self.list_box.pack(side="left", fill="both", expand=True)
        self.list_box.grid_columnconfigure(0, weight=1, uniform="e")
        self.list_box.grid_columnconfigure(1, weight=1, uniform="e")
        self.box = T.Card(side, fill=T.PRIMARY_SOFT, border=T.PRIMARY_LINE, radius=14,
                          shadow=False)
        self.box.pack(fill="x")
        self.box_body = tk.Frame(self.box.body, bg=T.PRIMARY_SOFT)
        self.box_body.pack(fill="x", padx=14, pady=14)
        self.box_title = tk.Label(self.box_body, text="还有 1 项没过", bg=T.PRIMARY_SOFT,
                                  fg=T.TEXT, font=T.f(13.5, "bold"), anchor="w")
        self.box_title.pack(fill="x")
        self.box_desc = tk.Label(self.box_body, text="", bg=T.PRIMARY_SOFT, fg=T.T2,
                                 font=T.f(11.8), anchor="w", justify="left", wraplength=238)
        self.box_desc.pack(fill="x", pady=(6, 0))

        plat = T.Card(side, shadow=False, radius=12)
        plat.pack(fill="x", pady=(10, 0))
        pb = tk.Frame(plat.body, bg=T.CARD)
        pb.pack(fill="x", padx=14, pady=12)
        tk.Label(pb, text="今天发哪些平台", bg=T.CARD, fg=T.T4, font=T.f(11.5),
                 anchor="w").pack(fill="x")
        row = tk.Frame(pb, bg=T.CARD)
        row.pack(fill="x", pady=(8, 8))
        self.chip_tmall = T.Chip(row, "光合", kind="on", h=26, fs=11.5, dot=True,
                                 command=lambda: self.app.toggle_plat("tmall"))
        self.chip_tmall.pack(side="left")
        self.chip_douyin = T.Chip(row, "抖音", kind="on", h=26, fs=11.5, dot=True,
                                  command=lambda: self.app.toggle_plat("douyin"))
        self.chip_douyin.pack(side="left", padx=(8, 0))
        tk.Label(pb, text="不勾的平台，后面所有步骤都会跳过它（平台状态列也不会写）。",
                 bg=T.CARD, fg=T.T4, font=T.f(11.8), anchor="w", justify="left",
                 wraplength=232).pack(fill="x")

        log_wrap = tk.Frame(body, bg=T.CARD)
        log_wrap.pack(fill="both", expand=True, padx=16, pady=(0, 14))
        log_head = tk.Frame(log_wrap, bg=T.CARD)
        log_head.pack(fill="x", pady=(0, 6))
        tk.Label(log_head, text="自检明细", bg=T.CARD, fg=T.T4, font=T.f(11.5),
                 anchor="w").pack(side="left")
        self.table_test_btn = T.Btn(log_head, "测试钉钉读表", self.test_table, size="sm")
        self.table_test_btn.pack(side="right")
        T.Btn(log_head, "打开错误日志", self.open_errors, size="sm").pack(side="right", padx=6)
        self.log = T.LogBox(log_wrap, fs=11)
        self.log.pack(fill="both", expand=True)

        self._snap: dict | None = None
        self._shop_ok = False
        self._tmall_ok = False
        self._tmall_detail = "待检查"
        self._busy = False

    # ---------- 渲染 ----------
    def _items(self) -> list[tuple[str, bool, str, bool]]:
        """(显示名, 是否通过, 说明, 是否必过)"""
        snap = self._snap or {"items": []}
        by = {name: (ok, detail) for name, ok, detail, must in snap.get("items", [])}
        out = []
        for label, key, fallback in ENV_NAMES:
            if key is None:
                out.append((label, self._tmall_ok, self._tmall_detail, True))
                continue
            ok, detail = by.get(key, (False, "未检查"))
            out.append((label, ok, detail or fallback, True))
        return out

    def render(self) -> None:
        for w in self.list_box.winfo_children():
            w.destroy()
        items = self._items()
        for i, (name, ok, detail, _must) in enumerate(items):
            r, c = divmod(i, 2)
            self._env_item(self.list_box, name, ok, detail).grid(
                row=r, column=c, sticky="nsew", padx=(0, 10) if c == 0 else (0, 0),
                pady=(0, 9))

        bad = sum(1 for _n, ok, _d, _m in items if not ok)
        self.box_title.configure(text="8 项全部通过" if not bad else f"还有 {bad} 项没过")
        if bad:
            self.box.set_fill(T.PRIMARY_SOFT, T.PRIMARY_LINE)
            self.box_body.configure(bg=T.PRIMARY_SOFT)
            self.box_title.configure(bg=T.PRIMARY_SOFT)
            names = [n for n, ok, _d, _m in items if not ok]
            self.box_desc.configure(
                bg=T.PRIMARY_SOFT,
                text="、".join(names) + " 没过。按右侧按钮补一下；"
                     "只发抖音的话可以先跳过。")
        else:
            self.box.set_fill(T.GREEN_SOFT, "#C9EEDF")
            self.box_body.configure(bg=T.GREEN_SOFT)
            self.box_title.configure(bg=T.GREEN_SOFT)
            self.box_desc.configure(bg=T.GREEN_SOFT,
                                    text="今天这一批可以发了。点右上角【环境没问题，下一步 →】往下走。")

        self.log.delete("1.0", "end")
        for name, ok, detail, _m in items:
            self.log.insert("end", ("✔ " if ok else "✘ "), ("ok",) if ok else ("no",))
            self.log.insert("end", f"{name}  " + ("ok" if ok else "失败")
                            + (f"（{detail}）" if detail else "") + "\n")
        self.log.insert("end", f"=== 自检结束 · {'1 项未通过' if bad == 1 else (str(bad) + ' 项未通过' if bad else '全部通过')} ===\n",
                        ("dim",))
        # 从第一行开始显示（超出高度时不要停在最后一行，否则第一行被截掉）
        try:
            self.log.text.see("1.0")
        except Exception:
            pass
        snap = self._snap or {"items": []}
        by = {name: ok for name, ok, _detail, _must in snap.get("items", [])}
        if by:
            core_ok = all(by.get(k, False) for k in ("钉钉登录", "浏览器", "dws shim"))
            shop_ok = bool(by.get("抖店登录态", False))
            self._shop_ok = shop_ok
            self.app.rail.set_env("core",
                                  "钉钉 / 浏览器 / dws 就绪" if core_ok else "基础环境有缺项",
                                  core_ok)
            self.app.rail.set_env("shop",
                                  "抖店已登录" if shop_ok else "抖店未登录",
                                  shop_ok)
        self.app.rail.set_env("tmall", "光合已登录" if self._tmall_ok else "光合登录态待检查",
                              self._tmall_ok)
        self.app.refresh_chips()

    def _env_item(self, parent, name: str, ok: bool, detail: str):
        """单张检查卡：固定 58px（= Demo padding 12 + 内容 34），内容垂直居中。"""
        bg = T.WARN_SOFT if not ok else "#FCFCFE"
        card = tk.Frame(parent, bg=bg, height=58, highlightthickness=1,
                        highlightbackground="#F5E1CC" if not ok else T.LINE, bd=0)
        card.grid_propagate(False)
        icon = tk.Canvas(card, width=22, height=22, bg=bg, highlightthickness=0, bd=0)
        icon.place(x=13, rely=0.5, anchor="w")
        icon.create_oval(0, 0, 22, 22, fill=T.GREEN if ok else T.ORANGE, outline="")
        icon.create_text(11, 11, text="✓" if ok else "!", fill="#FFFFFF",
                         font=T.f(11, "bold"))
        txt = tk.Frame(card, bg=bg)
        txt.place(x=45, rely=0.5, anchor="w")
        tk.Label(txt, text=name, bg=bg, fg=T.TEXT, font=T.f(12.5, "bold"),
                 anchor="w", pady=0).pack(anchor="w")
        tk.Label(txt, text=detail, bg=bg, fg=T.T4, font=T.f(11),
                 anchor="w", pady=0).pack(anchor="w", pady=(2, 0))
        if not ok:
            act = self._action_for(name)
            if act:
                label, fn = act
                b = T.Btn(card, label, size="sm", bg=bg, command=fn)
                b.place(relx=1.0, x=-13, rely=0.5, anchor="e")
        return card

    def _action_for(self, name: str):
        """每一项没过时右侧给什么按钮、点了干什么。

        新机器上最容易卡住的是「抖店未登录」和「浏览器缺失」：以前只有光合那行有按钮，
        另外几行只能看不能用，同事就停在第 1 步不知道下一步点哪里。
        """
        table = {
            "光合登录态": ("扫码登录", self.login_tmall),
            "光合登录文件": ("扫码登录", self.login_tmall),
            "抖店登录态": ("扫码登录", self.login_douyin),
            "浏览器 Chromium": ("准备浏览器", self.install_browser),
            "钉钉登录": ("怎么登录？", self.help_dingtalk),
            "dws 命令": ("怎么登录？", self.help_dingtalk),
            "mpau 上传器": ("怎么办？", self.help_mpau),
            "ffmpeg": ("怎么办？", self.help_ffmpeg),
        }
        return table.get(name)

    # ---- 失败必须看得见：只写日志等于没提示 ----
    def _fail(self, title: str, err, what: str) -> None:
        self.app.status_done(title)
        what += "\n" + diag.report_hint(title, err)
        self.log.line(f"❌ {title}：{err}", "no")
        m = T.Modal(self.app, 560, 300, title=title)
        body = tk.Frame(m.body, bg=T.CARD)
        body.pack(fill="both", expand=True, padx=18, pady=14)
        tk.Label(body, text=str(err)[:400], bg=T.CARD, fg=T.RED, font=T.f(12),
                 anchor="w", justify="left", wraplength=500).pack(fill="x")
        tk.Frame(body, bg=T.WARN_SOFT).pack(fill="x", pady=(12, 0))
        tk.Label(body, text=what, bg=T.WARN_SOFT, fg=T.WARN, font=T.f(12),
                 anchor="w", justify="left", wraplength=500).pack(fill="x", padx=12, pady=10)
        foot = tk.Frame(m.body, bg="#FCFCFE")
        foot.pack(fill="x", side="bottom")
        tk.Frame(foot, bg=T.LINE2, height=1).pack(fill="x")
        inner = tk.Frame(foot, bg="#FCFCFE")
        inner.pack(fill="x", padx=18, pady=12)
        T.Btn(inner, "再试一次", lambda: (m.close(), self.recheck()),
              kind="primary").pack(side="right")
        T.Btn(inner, "知道了", m.close).pack(side="right", padx=(0, 8))
        m.show()

    def help_dingtalk(self) -> None:
        self._tip("钉钉登录（dws）怎么来", [
            "程序读写钉钉 AI 表格走 dws，登录态由**千问办公**提供。",
            "1. 打开千问办公并登录你的钉钉账号；",
            "2. 确认是当前这台电脑、当前这个钉钉组织；",
            "3. 回到这里点【重新自检】。",
            "如果只有「dws 命令」没过，请确认修复包的 bin\\dws.exe 在主程序旁的 bin 文件夹里。"])

    def help_mpau(self) -> None:
        self._tip("mpau 发布执行器缺失", [
            "mpau 随安装包一起带，装在：<安装目录>\\multi-platform-auto-upload",
            "自检说找不到，通常是安装第 1、2 步没跑完。",
            "重新运行一次安装包；还不行就把 <安装目录>\\install_log.txt 发给开发的人。"])

    def help_ffmpeg(self) -> None:
        self._tip("ffmpeg 缺失的影响", [
            "ffmpeg 只用于「大视频上传前压成 1080p」。",
            "缺它时：小视频照常发；超过平台体积限制的大文件会上传失败。",
            "补法：重新运行安装包，或把 bin\\ffmpeg.exe 放到安装目录的 bin 下。"])

    # ---------- 动作 ----------
    def open_errors(self) -> None:
        try:
            os.startfile(diag.error_folder())
        except OSError as exc:
            ui.warn(self, "打不开错误日志目录", str(exc))

    def test_table(self) -> None:
        self.table_test_btn.state(["disabled"])
        self.table_test_btn.set_text("正在读表…")

        def work():
            from .lifecycle import WorkStopped
            try:
                message = env_check.test_table_connection()
                ok = True
            except WorkStopped:
                if not self.app.workers.stop.is_set():
                    msg = "后台任务已中断，部分操作结果待核对（请勿盲目重复提交）"
                    def recover():
                        self.table_test_btn.state(["!disabled"])
                        self.table_test_btn.set_text("测试钉钉读表")
                        self.log.line(f"⚠ {msg}", "no")
                    self.app._ui(recover)
                raise
            except Exception as exc:
                message = f"读表测试失败：{exc}\n\n{diag.report_hint('钉钉主表 · 只读测试', exc)}"
                ok = False

            def finish():
                self.table_test_btn.state(["!disabled"])
                self.table_test_btn.set_text("测试钉钉读表")
                self.log.line(message, "ok" if ok else "no")
                if ok:
                    self.app.toast(message)
                else:
                    ui.error(self.app, "钉钉主表 · 只读测试", message)
            self.app._ui(finish)
        thread = self.app.workers.start(work, name="测试钉钉读表")
        if thread is None:
            self.table_test_btn.state(["!disabled"])
            self.table_test_btn.set_text("测试钉钉读表")

    def recheck(self) -> None:
        if self._busy:
            return
        self._busy = True
        if callable(getattr(self.log, "delete", None)):
            self.log.delete("1.0", "end")
        if callable(getattr(self.log, "insert", None)):
            self.log.insert("end", "正在重新自检环境…\n", ("dim",))
        elif callable(getattr(self.log, "line", None)):
            self.log.line("正在重新自检环境…", "dim")
        self.app.status("正在自检环境（钉钉 / 浏览器 / 登录态）…")
        self.btn_next.set_text("自检中…")
        self.btn_next.state(["disabled"])

        def work():
            from .lifecycle import WorkStopped
            finished = False
            interrupted = False
            try:
                try:
                    snap, err = env_check.snapshot(), None
                except Exception as exc:  # noqa: BLE001
                    snap, err = None, exc

                def apply_snap():
                    if err is not None:
                        self._busy = False
                        self.btn_next.set_text("环境没问题，下一步 →")
                        self.btn_next.state(["!disabled"])
                        self.app.status_done("自检失败")
                        self.log.line(f"✘ 自检失败：{err}\n{diag.report_hint('环境自检', err)}", "no")
                        return
                    self._snap = snap
                    if ui.is_headless():
                        self._busy = False
                        self.btn_next.set_text("环境没问题，下一步 →")
                        self.btn_next.state(["!disabled"])
                        self.render()
                        self.app.status_done("自检完成")
                    else:
                        self._tmall_detail = "正在校验光合登录态…"
                        self.render()
                        self.app.status("正在校验光合登录态…")

                self.app._ui(apply_snap)
                if err is not None or ui.is_headless():
                    finished = True
                    return
                checkpoint()

                by = {name: ok for name, ok, _detail, _must in snap.get("items", [])}
                if not by.get("mpau", False):
                    tmall_ok, tmall_detail = False, "mpau 无法启动，请查看「mpau 上传器」的报错"
                elif not by.get("光合登录文件", False):
                    tmall_ok, tmall_detail = False, "缺少登录文件"
                else:
                    try:
                        r = env_check.check_tmall(retries=1)
                        tmall_ok = bool(r.get("ok"))
                        tmall_detail = ("已登录 · 校验通过" if tmall_ok
                                        else (r.get("out") or "校验未通过，请重新扫码")[-120:])
                    except Exception as exc:  # noqa: BLE001
                        tmall_ok, tmall_detail = False, f"校验异常：{exc}"[:60]

                def apply_tmall():
                    self._busy = False
                    self._tmall_ok = tmall_ok
                    self._tmall_detail = tmall_detail
                    self.btn_next.set_text("环境没问题，下一步 →")
                    self.btn_next.state(["!disabled"])
                    self.render()
                    self.app.status_done("自检完成")

                self.app._ui(apply_tmall)
                finished = True
            except WorkStopped:
                interrupted = True
                raise
            finally:
                if not finished:
                    def reset_busy(was_interrupted=interrupted):
                        self._busy = False
                        self.btn_next.set_text("环境没问题，下一步 →")
                        self.btn_next.state(["!disabled"])
                        if was_interrupted and not self.app.workers.stop.is_set():
                            self.log.line("⚠ 环境自检已中断，可点击【重新自检】重试", "no")
                        self.app.status_done("环境自检已中断" if was_interrupted else "自检已中止")
                    self.app._ui(reset_busy)

        thread = self.app.workers.start(work, name="环境自检")
        if thread is None:
            self._busy = False
            self.btn_next.set_text("环境没问题，下一步 →")
            self.btn_next.state(["!disabled"])
            self.app.status_done("已取消自检")

    def login_douyin(self) -> None:
        self.app.status("正在打开抖店登录窗口（浏览器启动约 5~10 秒）…")
        self.log.line("正在打开抖店登录窗口…", "dim")

        def work():
            from .lifecycle import WorkStopped
            try:
                r = env_check.login_douyin(
                    log=lambda m: self.app._ui(lambda msg=m: self.log.line(str(msg), "dim")))
            except WorkStopped:
                if not self.app.workers.stop.is_set():
                    def on_stop():
                        self.log.line("⚠ 抖店扫码登录已中断，可重新点击登录", "no")
                        self.app.status_done("抖店扫码登录已中断")
                    self.app._ui(on_stop)
                raise
            except Exception as exc:  # noqa: BLE001
                self.app._ui(lambda e=exc: self._fail(
                    "抖店扫码登录失败", e,
                    "先确认「浏览器 Chromium」一项已通过（没通过点它的【准备浏览器】）；"
                    "仍不行就重新运行安装包。"))
                return

            def apply(r=r):
                saved = (r or {}).get("saved") or []
                if "douyin_shop" in saved:
                    self.log.line("抖店登录态已保存", "ok")
                    self.app.status_done("抖店登录成功")
                    self.recheck()
                else:
                    reason = "等待扫码超时" if (r or {}).get("timeout") else "未检测到抖店登录完成"
                    self.app.status_done(reason)
                    self.log.line(reason + "，本次未保存抖店登录态", "no")
                    self._tip("抖店登录没保存上", [
                        reason + "，可以再点一次【登录抖店（扫码）】。",
                        "请在弹出的抖店窗口扫码并进入后台，程序会自动保存登录态并关闭窗口。"])

            self.app._ui(apply)

        thread = self.app.workers.start(work, name="抖店扫码登录")
        if thread is None:
            self.app.status_done("已取消抖店登录")

    def install_browser(self) -> None:
        self.app.status("正在准备浏览器运行时（Chromium）…")
        self.log.line("正在准备浏览器运行时…", "dim")

        def work():
            from .lifecycle import WorkStopped
            try:
                ok = env_check.install_browser(
                    log=lambda m: self.app._ui(lambda msg=m: self.log.line(str(msg), "dim")))
            except WorkStopped:
                if not self.app.workers.stop.is_set():
                    def on_stop():
                        self.log.line("⚠ 准备浏览器已中断，可稍后重试", "no")
                        self.app.status_done("准备浏览器已中断")
                    self.app._ui(on_stop)
                raise
            except Exception as exc:  # noqa: BLE001
                self.app._ui(lambda e=exc: self._fail("准备浏览器失败", e,
                                                     "安装包已带 Chromium；若被删掉，"
                                                     "重新运行安装包会恢复。"))
                return
            self.app._ui(lambda: (self.app.status_done("浏览器准备完成" if ok else "浏览器准备失败"),
                                  self.recheck()))

        thread = self.app.workers.start(work, name="准备浏览器")
        if thread is None:
            self.app.status_done("已取消准备浏览器")

    def login_tmall(self) -> None:
        self.app.status("正在打开光合登录窗口，请在浏览器里扫码…")
        self._tmall_detail = "正在扫码登录…"
        self.render()

        def work():
            from .lifecycle import WorkStopped
            ok, detail = False, ""
            try:
                r = env_check.login_tmall()
                ok = bool(r.get("ok")) if isinstance(r, dict) else True
                detail = "已登录 · 刚刚校验通过" if ok else str((r or {}).get("out", ""))[-120:]
            except WorkStopped:
                if not self.app.workers.stop.is_set():
                    def on_stop():
                        self._tmall_detail = "扫码登录已中断，请重试"
                        self.render()
                        self.log.line("⚠ 光合扫码登录已中断，可重新点击登录", "no")
                        self.app.status_done("光合扫码登录已中断")
                    self.app._ui(on_stop)
                raise
            except Exception as exc:  # noqa: BLE001
                detail = f"{type(exc).__name__}: {exc}；{diag.report_hint('光合登录', exc)}"

            def apply():
                self._tmall_ok = ok
                self._tmall_detail = detail or ("已登录" if ok else "登录失败")
                self.render()
                self.app.status_done("光合登录成功" if ok else "光合登录失败")
            self.app._ui(apply)

        thread = self.app.workers.start(work, name="光合扫码登录")
        if thread is None:
            self._tmall_detail = "未启动光合扫码登录"
            self.render()
            self.app.status_done("已取消光合登录")

    def next_step(self) -> None:
        if self.app.plat.get("tmall") and not self._tmall_ok:
            self._ask_tmall()
            return
        if self.app.plat.get("douyin") and not self._shop_ok:
            self._ask_douyin()
            return
        self.app.after_env()

    def _tip(self, title: str, lines: list[str]) -> None:
        m = T.Modal(self.app, 560, 160 + 34 * len(lines), title=title)
        body = tk.Frame(m.body, bg=T.CARD)
        body.pack(fill="both", expand=True, padx=18, pady=14)
        for ln in lines:
            tk.Label(body, text=ln, bg=T.CARD, fg=T.T2, font=T.f(12.5), anchor="w",
                     justify="left", wraplength=500).pack(fill="x", pady=4)
        foot = tk.Frame(m.body, bg="#FCFCFE")
        foot.pack(fill="x", side="bottom")
        tk.Frame(foot, bg=T.LINE2, height=1).pack(fill="x")
        inner = tk.Frame(foot, bg="#FCFCFE")
        inner.pack(fill="x", padx=18, pady=12)
        T.Btn(inner, "重新自检", lambda: (m.close(), self.recheck()),
              kind="primary").pack(side="right")
        T.Btn(inner, "知道了", m.close).pack(side="right", padx=(0, 8))
        m.show()

    def _ask_douyin(self) -> None:
        m = T.Modal(self.app, 560, 300, title="抖店还没登录")
        body = tk.Frame(m.body, bg=T.CARD)
        body.pack(fill="both", expand=True, padx=18, pady=14)
        for k, v, color in (("抖店登录态", "未登录", T.WARN),
                            ("今天要发的平台", "光合 抖音", T.TEXT)):
            row = tk.Frame(body, bg=T.CARD)
            row.pack(fill="x", pady=7)
            tk.Label(row, text=k, bg=T.CARD, fg=T.T3, font=T.f(12.5), anchor="w"
                     ).pack(side="left")
            tk.Label(row, text=v, bg=T.CARD, fg=color, font=T.f(12.5, "bold"),
                     anchor="e").pack(side="right")
            tk.Frame(body, bg="#F0F1F6", height=1).pack(fill="x")
        note = tk.Frame(body, bg=T.WARN_SOFT)
        note.pack(fill="x", pady=(12, 0))
        tk.Label(note, text="不登录抖店，抖音这一路会失败（挂商品、取商品ID 都要用抖店后台）。\n"
                            "想现在扫码就点【扫码登录】；今天只发光合就点【只发光合，继续】。",
                 bg=T.WARN_SOFT, fg=T.WARN, font=T.f(12), justify="left", anchor="w",
                 wraplength=500).pack(fill="x", padx=12, pady=10)
        foot = tk.Frame(m.body, bg="#FCFCFE")
        foot.pack(fill="x", side="bottom")
        tk.Frame(foot, bg=T.LINE2, height=1).pack(fill="x")
        inner = tk.Frame(foot, bg="#FCFCFE")
        inner.pack(fill="x", padx=18, pady=12)
        T.Btn(inner, "扫码登录", lambda: (m.close(), self.login_douyin()),
              kind="primary").pack(side="left")
        T.Btn(inner, "只发光合，继续",
              lambda: (m.close(), self.app.after_env(tmall_only=True)),
              kind="primary").pack(side="right")
        T.Btn(inner, "取消", m.close).pack(side="right", padx=(0, 8))
        m.show()

    def _ask_tmall(self) -> None:
        m = T.Modal(self.app, 560, 300, title="光合还没登录")
        body = tk.Frame(m.body, bg=T.CARD)
        body.pack(fill="both", expand=True, padx=18, pady=14)
        for k, v, color in (("光合登录态", "已过期", T.WARN),
                            ("今天要发的平台", "光合 抖音", T.TEXT)):
            row = tk.Frame(body, bg=T.CARD)
            row.pack(fill="x", pady=7)
            tk.Label(row, text=k, bg=T.CARD, fg=T.T3, font=T.f(12.5), anchor="w"
                     ).pack(side="left")
            tk.Label(row, text=v, bg=T.CARD, fg=color, font=T.f(12.5, "bold"),
                     anchor="e").pack(side="right")
            tk.Frame(body, bg="#F0F1F6", height=1).pack(fill="x")
        note = tk.Frame(body, bg=T.WARN_SOFT)
        note.pack(fill="x", pady=(12, 0))
        tk.Label(note, text="现在点发布，光合那一路会失败（报 cookie 过期），抖音那一路不受影响。\n"
                            "想先扫个码就点【扫码登录】；只想发抖音就点【只发抖音，继续】。",
                 bg=T.WARN_SOFT, fg=T.WARN, font=T.f(12), justify="left", anchor="w",
                 wraplength=500).pack(fill="x", padx=12, pady=10)
        foot = tk.Frame(m.body, bg="#FCFCFE")
        foot.pack(fill="x", side="bottom")
        tk.Frame(foot, bg=T.LINE2, height=1).pack(fill="x")
        inner = tk.Frame(foot, bg="#FCFCFE")
        inner.pack(fill="x", padx=18, pady=12)
        T.Btn(inner, "扫码登录", lambda: (m.close(), self.login_tmall()),
              kind="primary").pack(side="left")
        T.Btn(inner, "只发抖音，继续", lambda: (m.close(), self.app.after_env(douyin_only=True)),
              kind="primary").pack(side="right")
        T.Btn(inner, "取消", m.close).pack(side="right", padx=(0, 8))
        m.show()


class App(tk.Tk):
    W, H = 1280, 800

    def __init__(self) -> None:
        super().__init__()
        self.workers = Workers()
        self.monitor_hub = MonitorHub()
        self._monitor_notified_keys: set[tuple] = set()
        self._monitor_notified_order: list[tuple] = []
        self.close_controller = None
        self.recheck_scheduler = None
        self.title("馋嘴狗 · 一键分发工具")
        max_w, max_h = self.maxsize()
        self.minsize(min(1120, max_w), min(720, max_h))
        self.geometry(f"{min(self.W, max_w)}x{min(self.H, max_h)}")
        if self.tk.call("tk", "windowingsystem") == "win32" and (max_w < self.W or max_h < self.H):
            self.state("zoomed")
        self.configure(bg=T.BG)
        T.apply_icon(self)
        T.apply_ttk_style(self)

        self._step = 1
        self._done: dict[int, bool] = {}
        self._skip: dict[int, bool] = {}
        self.plat = {"tmall": True, "douyin": True}
        self._uiq: "queue.Queue" = queue.Queue()
        self._foot_busy = False
        self._hidden_notices: list[tuple[str, str]] = []

        self.rail = Rail(self, self._nav_click)
        self.rail.place(x=0, y=0, width=212, relheight=1)

        self.main = tk.Frame(self, bg=T.BG)
        self.main.place(x=212, y=0, relwidth=1.0, width=-212, relheight=1)
        self.foot = StatusBar(self.main)
        self.foot.pack(side="bottom", fill="x")
        self.foot.pack_propagate(False)

        content = tk.Frame(self.main, bg=T.BG)
        content.pack(fill="both", expand=True, padx=22, pady=(14, 0))
        self.content = content
        content.grid_columnconfigure(0, weight=1)
        content.grid_rowconfigure(3, weight=1)

        # 页头：用 Canvas 画标题（Label 的行高会比 CSS 高 8~16px，会把下面的步骤条顶下去）
        head = tk.Frame(content, bg=T.BG, height=49)
        head.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        head.grid_propagate(False)
        head.pack_propagate(False)
        title_cv = tk.Canvas(head, bg=T.BG, highlightthickness=0, bd=0)
        title_cv.pack(side="left", fill="both", expand=True)
        title_cv.create_text(0, 1, text="今天要发布什么？", anchor="nw", fill=T.TEXT,
                             font=T.f(22, "bold"))
        title_cv.create_text(0, 31, text="第一次用先在 ② 更新一次商品对照表；之后按下面 7 步走，每一步做完就往下走。",
                             anchor="nw", fill=T.T3, font=T.f(12.5))
        self.head_right = tk.Frame(head, bg=T.BG)
        self.head_right.pack(side="right", anchor="n")
        self.chip_env = T.Chip(self.head_right, "环境待确认", kind="bad", dot=True)
        self.chip_env.pack(side="left")
        self.chip_tmall = T.Chip(self.head_right, "光合待登录", kind="bad", dot=True)
        self.chip_tmall.pack(side="left", padx=(8, 0))

        bar_card = T.Card(content, height=T.STEP_H, shadow=True, radius=16)
        bar_card.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        bar_card.grid_propagate(False)
        bar_card.pack_propagate(False)
        self.bar = T.StepBar(bar_card.body, command=self.goto)
        self.bar.pack(fill="both", expand=True, padx=T.STEP_PAD_X, pady=T.STEP_PAD_Y)

        self.monitor_slot = tk.Frame(content, bg=T.BG)
        self.monitor_slot.grid(row=2, column=0, sticky="ew")
        self.monitor_slot.grid_remove()
        self.monitor_banner = MonitorBanner(
            self.monitor_slot,
            self.monitor_hub,
            on_visibility_change=self._on_monitor_banner_visibility,
            on_snapshot_ui=self._on_monitor_snapshot_ui,
            ui_dispatch=self._ui,
        )

        self.stage = tk.Frame(content, bg=T.BG)
        self.stage.grid(row=3, column=0, sticky="nsew")

        # 七步卡片（下面永远只显示一张）
        self.env_step = EnvStep(self)
        self.tab_map = MapStep(self, monitor_hub=self.monitor_hub)
        self.tab_import = ImportStep(self, monitor_hub=self.monitor_hub)
        self.sched_step = SchedStep(self)
        self.review_step = ReviewStep(self, monitor_hub=self.monitor_hub)
        self.tab_publish = PublishPanel(self, monitor_hub=self.monitor_hub)
        self.steps = {1: self.env_step.card, 2: self.tab_map.card,
                      3: self.tab_import.card, 4: self.sched_step.card,
                      5: self.review_step.card, 6: self.tab_publish.card6,
                      7: self.tab_publish.card7}

        self.after(60, self._pump_ui)
        self.update_notice = UpdateNotice(self, self.rail.footer)
        tk.Frame(self.rail.footer, bg="#F2F3F8", height=1).pack(fill="x", padx=4, pady=(8, 6))
        self.btn_export_log = T.Btn(self.rail.footer, "导出当前日志", self.export_current_log,
                                    kind="ghost", size="sm")
        self.btn_export_log.pack(fill="x", padx=4)
        runlog.record("系统", "主窗口已就绪")
        self.show(1)
        self.after(300, self.env_step.recheck)

    # ---------- 步骤切换 ----------
    def show(self, n: int) -> None:
        if self.workers.stop.is_set():
            return
        if n >= 5 and self.sched_step.writing:
            self.toast("正在写入本批排期，核对完成后即可检查或发布")
            return
        self._step = n
        for k, w in self.steps.items():
            if k == n:
                w.place(x=0, y=0, relwidth=1, relheight=1)
            else:
                w.place_forget()
        self.bar.update_state(n, self._done, self._skip)
        self.rail.select(NAV_OF_STEP[n])
        for s in (2, 3, 5):
            self.rail.set_badge(s, bool(self._done.get(s)), bool(self._skip.get(s)))
        self.foot.set(f"第 {n} / 7 步 · {STEPS[n - 1]}", round((n - 1) / 7 * 100))
        panel = {6: self.tab_publish, 7: self.tab_publish}.get(n)
        if panel is not None:
            panel.on_show(n)
        if n == 5:
            self.review_step.on_show()
        if n == 3:
            self.tab_import.on_show()
        if n == 4:
            self.sched_step.on_show()

    def goto(self, n: int) -> None:
        self.show(n)

    def mark_done(self, n: int) -> None:
        self._done[n] = True
        self._skip.pop(n, None)
        self.show(self._step if self._step == n else n)

    def after_step(self, n: int, go: int | None = None) -> None:
        self._done[n] = True
        self.show(go if go is not None else min(7, n + 1))

    def mark_skip(self, n: int) -> None:
        self._skip[n] = True
        self.show(min(7, n + 1))

    def after_env(self, douyin_only: bool = False, tmall_only: bool = False) -> None:
        if douyin_only:
            self.plat["tmall"] = False
        if tmall_only:
            self.plat["douyin"] = False
        self._done[1] = True
        env_check.mark_confirmed()
        self.refresh_chips()
        self.toast("环境已确认，进入第 2 步")
        self.show(2)

    def toggle_plat(self, key: str) -> None:
        self.plat[key] = not self.plat.get(key, True)
        self.refresh_chips()

    def refresh_chips(self) -> None:
        try:
            ok = bool(getattr(self.env_step, "_tmall_ok", False))
            txt = "光合已登录" if ok else "光合待登录"
            if not self.plat.get("tmall"):
                txt += "（不发）"
            self.chip_tmall.set(txt, "ok" if ok else "bad")
        except Exception:
            pass
        try:
            self.chip_env.set("环境已确认" if self._done.get(1) else "环境待确认",
                              "ok" if self._done.get(1) else "bad")
        except Exception:
            pass
        try:
            st = self.env_step
            for w, key in ((st.chip_tmall, "tmall"), (st.chip_douyin, "douyin")):
                w.set("光合" if key == "tmall" else "抖音",
                      "on" if self.plat.get(key) else "plain")
        except Exception:
            pass
        try:
            self.tab_publish.sync_bulk()
        except Exception:
            pass

    def _nav_click(self, key: str) -> None:
        self.goto({"home": 1, "map": 2, "import": 3, "review": 5, "publish": 6}[key])

    # 兼容旧代码（importer 写完表要跳 ③）
    def _switch(self, key: str) -> None:
        self._nav_click(key)

    # ---------- 底部状态条 ----------
    def status(self, text: str, pct: int | None = None) -> None:
        def apply():
            self._foot_busy = True
            self.foot.set(text, pct if pct is not None else 0)
        self._ui(apply)

    def status_done(self, text: str = "完成", *, hold: int = 2500) -> None:
        def apply():
            self._foot_busy = False
            self.foot.set(text, 100)
            self.after(hold, self.status_idle)
        self._ui(apply)

    def status_idle(self) -> None:
        if self.workers.stop.is_set() or getattr(self, "_foot_busy", False):
            return
        try:
            self.foot.set(f"第 {self._step} / 7 步 · {STEPS[self._step - 1]}",
                          round((self._step - 1) / 7 * 100))
        except Exception:
            pass

    def queue_hidden_notice(self, title: str, text: str) -> None:
        if not hasattr(self, "_hidden_notices"):
            self._hidden_notices = []
        if len(self._hidden_notices) >= 10:
            self._hidden_notices.pop(0)
        self._hidden_notices.append((title, text))

    def flush_hidden_notices(self) -> None:
        notices = getattr(self, "_hidden_notices", None)
        if not notices:
            return
        pending = list(notices)
        notices.clear()
        for title, text in pending:
            first_line = str(text).strip().splitlines()[0] if str(text).strip() else ""
            try:
                self.env_step.log.line(f"⚠ 后台提示 [{title}]：{first_line[:200]}", "no")
            except Exception:
                pass
        last_title, _ = pending[-1]
        self.toast(f"后台期间有 {len(pending)} 条提示（{last_title}），详见日志")

    def report_callback_exception(self, exc_type, exc, tb):
        msg = diag.body(exc, "界面操作失败")
        if ui.is_hidden(self):
            runlog.record("界面异常", f"隐藏态拦截回调异常：{type(exc).__name__}: {exc}")
            self.queue_hidden_notice("界面操作失败", msg)
            return
        ui.error(self, "界面操作失败", msg)

    def _ui(self, fn) -> None:
        if self.workers.stop.is_set():
            return
        if threading.current_thread() is threading.main_thread():
            try:
                fn()
            except Exception as exc:
                self.report_callback_exception(type(exc), exc, exc.__traceback__)
        else:
            self._uiq.put(fn)

    def _pump_ui(self) -> None:
        try:
            while True:
                fn = self._uiq.get_nowait()
                if self.workers.stop.is_set():
                    continue
                try:
                    fn()
                except Exception as exc:
                    self.report_callback_exception(type(exc), exc, exc.__traceback__)
        except queue.Empty:
            pass
        self.after(60, self._pump_ui)

    # ---------- 导出当批日志 ----------
    def export_current_log(self, dest: str | Path | None = None) -> Path | None:
        """导出当批运行日志（默认保存到桌面，供排查修复 bug 使用）。"""
        target = Path(dest) if dest else None
        if target is None:
            initial_dir = str(diag.error_folder())
            chosen = filedialog.asksaveasfilename(
                parent=self,
                title="导出当前批次运行日志",
                initialdir=initial_dir,
                initialfile=runlog.default_export_name(),
                defaultextension=".txt",
                filetypes=[("文本日志", "*.txt"), ("所有文件", "*.*")],
            )
            if not chosen:
                return None
            target = Path(chosen)
        try:
            info = runlog.export_current_batch(target)
        except Exception as exc:  # noqa: BLE001
            ui.error(self, "导出日志失败", diag.body(exc, "导出当前日志"))
            return None
        self.foot.set(f"已导出当前日志：{info['path']}")
        self.toast(f"已导出当前日志：{info['path'].name}")
        return info["path"]

    def is_monitor_busy(self) -> bool:
        return self.monitor_hub.is_busy()

    def _refresh_monitor_banner(self) -> None:
        banner = getattr(self, "monitor_banner", None)
        if banner is not None:
            banner._refresh_monitor_banner()

    def _on_monitor_banner_visibility(self, visible: bool) -> None:
        slot = getattr(self, "monitor_slot", None)
        if slot is None or not T._alive(slot):
            return
        if visible:
            slot.grid(row=2, column=0, sticky="ew")
        else:
            slot.grid_remove()

    def _is_window_hidden(self) -> bool:
        cc = getattr(self, "close_controller", None)
        if cc is not None:
            fn = getattr(cc, "is_hidden", None)
            if callable(fn):
                try:
                    return bool(fn())
                except Exception:
                    pass
        return ui.is_hidden(self)

    def _remember_monitor_notice_key(self, key: tuple) -> bool:
        keys = self.__dict__.get("_monitor_notified_keys")
        if keys is None:
            keys = set()
            self._monitor_notified_keys = keys
        order = self.__dict__.get("_monitor_notified_order")
        if order is None:
            order = []
            self._monitor_notified_order = order
        if key in keys:
            return False
        keys.add(key)
        order.append(key)
        while len(order) > 64:
            oldest = order.pop(0)
            keys.discard(oldest)
        return True

    def _on_monitor_snapshot_ui(self, snap: MonitorSnapshot) -> None:
        if not self._is_window_hidden():
            return
        if snap.phase == "done" and snap.round_no >= 2 and snap.blocked_count == 0:
            key = (snap.task_id, "done", snap.round_no)
            if self._remember_monitor_notice_key(key):
                self.queue_hidden_notice(
                    f"{snap.title or '自动监控'}已完成",
                    f"第 {snap.round_no} 轮自动监控重试已完成（{snap.done_count}/{snap.total_count}）。",
                )
        elif snap.phase == "paused_login":
            key = (snap.task_id, "paused_login", snap.round_no, snap.reason)
            if self._remember_monitor_notice_key(key):
                self.queue_hidden_notice(
                    f"{snap.title or '自动监控'}暂停：登录失效",
                    snap.reason or "平台登录态已失效，请恢复窗口后重新扫码登录。",
                )

    def destroy(self) -> None:
        banner = getattr(self, "monitor_banner", None)
        if banner is not None:
            try:
                banner.unsubscribe()
            except Exception:
                pass
        super().destroy()

    def notify_publish_finished(self) -> None:
        """发布批次结束后通知应用内光合自动复查调度器（按节流策略尽快核对）。"""
        if self.recheck_scheduler is not None:
            self.recheck_scheduler.trigger_soon()

    # ---------- toast ----------
    def toast(self, msg: str) -> None:
        try:
            lbl = tk.Label(self, text=msg, bg=T.TEXT, fg="#FFFFFF", font=T.f(12.5),
                           padx=14, pady=9)
            lbl.place(relx=1.0, rely=1.0, x=-18, y=-46, anchor="se")
            lbl.lift()
            self.after(2300, lbl.destroy)
        except Exception:
            pass


def main() -> None:  # pragma: no cover - 手工启动用
    App().mainloop()
