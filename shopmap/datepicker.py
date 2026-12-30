# -*- coding: utf-8 -*-
"""月历选择器（286px 圆角弹层）：选首日，早于「最早可排日期」的日子划掉。"""
from __future__ import annotations

import calendar
import datetime as _dt
import tkinter as tk
import tkinter.font as tkfont

from . import theme as T

WEEK = ["一", "二", "三", "四", "五", "六", "日"]


class DatePicker:
    KEY = "#FF00FE"

    def __init__(self, master, var: tk.StringVar, *, min_date=None, anchor=None):
        self.var = var
        self.min_date = min_date or _dt.date.today()
        cur = self._parse(var.get()) or self.min_date
        self.y, self.m = cur.year, cur.month
        self.top = tk.Toplevel(master)
        self.top.overrideredirect(True)
        self.top.configure(bg=self.KEY)
        try:
            self.top.attributes("-transparentcolor", self.KEY)
        except Exception:
            self.top.configure(bg=T.CARD)
        w, h = 286, 342
        try:
            if anchor is not None:
                ax = anchor.winfo_rootx()
                ay = anchor.winfo_rooty() + anchor.winfo_height() + 6
            else:
                ax, ay = master.winfo_rootx() + 200, master.winfo_rooty() + 200
            sw = self.top.winfo_screenwidth()
            sh = self.top.winfo_screenheight()
            ax = min(ax, sw - w - 10)
            ay = min(ay, sh - h - 10)
        except Exception:
            ax, ay = 200, 200
        self.top.geometry(f"{w}x{h}+{max(0, ax)}+{max(0, ay)}")
        self.cv = tk.Canvas(self.top, bg=self.KEY, highlightthickness=0, bd=0,
                            width=w, height=h)
        self.cv.pack(fill="both", expand=True)
        self.cv.bind("<Button-1>", self._click)
        self._hits: list[tuple[float, float, float, float, tuple]] = []
        self._over = tkfont.Font(font=T.f(12))
        self._over.configure(overstrike=1)
        self._draw()
        self.top.bind("<Escape>", lambda e: self.close())
        try:
            self.top.grab_set()
        except Exception:
            pass

    # ---------- 逻辑 ----------
    def _parse(self, s: str):
        try:
            return _dt.date.fromisoformat((s or "").strip())
        except Exception:
            return None

    def _pick(self, d: _dt.date) -> None:
        self.var.set(d.isoformat())
        self.close()

    def _shift(self, delta: int) -> None:
        m = self.m + delta
        y = self.y
        if m < 1:
            m, y = 12, y - 1
        if m > 12:
            m, y = 1, y + 1
        self.y, self.m = y, m
        self._draw()

    # ---------- 绘制 ----------
    def _draw(self) -> None:
        cv = getattr(self, "cv", None)
        if not T._alive(cv):
            return
        cv.delete("all")
        W, H = 286, 342
        T.round_rect(cv, 0, 0, W - 1, H - 1, 16, fill=T.CARD, outline=T.LINE)
        self._hits = []
        # 头部
        cv.create_text(38, 26, text="‹", fill=T.T2, font=T.f(15, "bold"))
        self._hits.append((18, 12, 58, 40, ("shift", -1)))
        T.round_rect(cv, 18, 14, 58, 40, 8, fill="#F6F7FA", outline="")
        cv.create_text(38, 26, text="‹", fill=T.T2, font=T.f(15, "bold"))
        cv.create_text(W / 2, 26, text=f"{self.y} 年 {self.m} 月", fill=T.TEXT,
                       font=T.f(12.5, "bold"))
        T.round_rect(cv, W - 58, 14, W - 18, 40, 8, fill="#F6F7FA", outline="")
        cv.create_text(W - 38, 26, text="›", fill=T.T2, font=T.f(15, "bold"))
        self._hits.append((W - 58, 12, W - 18, 40, ("shift", 1)))
        # 星期
        for i, wd in enumerate(WEEK):
            cv.create_text(12 + 20 + i * 38, 56, text=wd, fill=T.T4, font=T.f(10.5))
        # 格子
        first = _dt.date(self.y, self.m, 1)
        start = (first.weekday()) % 7
        days = calendar.monthrange(self.y, self.m)[1]
        sel = self._parse(self.var.get())
        for d in range(1, days + 1):
            idx = start + d - 1
            r, c = divmod(idx, 7)
            x = 12 + c * 38 + 19
            y = 78 + r * 30 + 14
            dt = _dt.date(self.y, self.m, d)
            dis = dt < self.min_date
            if sel == dt:
                T.round_rect(cv, x - 15, y - 13, x + 15, y + 13, 8, fill=T.PRIMARY,
                             outline="")
                cv.create_text(x, y, text=str(d), fill="#FFFFFF", font=T.f(12, "bold"))
            else:
                cv.create_text(x, y, text=str(d),
                               fill="#D6D9E4" if dis else T.TEXT,
                               font=self._over if dis else T.f(12))
            if not dis:
                self._hits.append((x - 16, y - 14, x + 16, y + 14, ("day", dt)))
        # 底部快捷
        fy = H - 44
        T.round_rect(cv, 12, fy, W / 2 - 5, fy + 28, 8, fill=T.PRIMARY_SOFT, outline="")
        cv.create_text((12 + W / 2 - 5) / 2, fy + 14, text="明天", fill=T.PRIMARY,
                       font=T.f(11.5, "bold"))
        self._hits.append((12, fy, W / 2 - 5, fy + 28, ("quick", 1)))
        T.round_rect(cv, W / 2 + 5, fy, W - 12, fy + 28, 8, fill=T.PRIMARY_SOFT, outline="")
        cv.create_text((W / 2 + 5 + W - 12) / 2, fy + 14, text="下周同一天", fill=T.PRIMARY,
                       font=T.f(11.5, "bold"))
        self._hits.append((W / 2 + 5, fy, W - 12, fy + 28, ("quick", 7)))

    def _click(self, e) -> None:
        for x1, y1, x2, y2, act in reversed(self._hits):
            if x1 <= e.x <= x2 and y1 <= e.y <= y2:
                kind, val = act
                if kind == "shift":
                    self._shift(val)
                elif kind == "day":
                    self._pick(val)
                elif kind == "quick":
                    self._pick(_dt.date.today() + _dt.timedelta(days=val))
                return
        # 点空白关掉
        self.close()

    def close(self) -> None:
        top = getattr(self, "top", None)
        self.top = None
        if top is not None:
            try:
                top.grab_release()
            except Exception:
                pass
            try:
                top.withdraw()
            except Exception:
                pass
            try:
                top.destroy()
            except Exception:
                pass
        self.cv = None
        self._over = None
        self._hits = []
        self.var = None