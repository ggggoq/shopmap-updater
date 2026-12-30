# -*- coding: utf-8 -*-
"""视觉层：色板 / 字体 / 自绘控件（1:1 对齐 ui_demo/demo_v2_wizard.html）。

为什么大面积自绘：tk 原生控件做不出 16px 圆角卡片、胶囊按钮、圆形步骤号、
带底色的两行「校验」列。CSS 里的这些效果这一层用 Canvas 画，几何数字直接照
Demo 的 px 写（字号也用「负数字号」= 像素高度，和 CSS 的 px 一一对应）。
"""
from __future__ import annotations

import sys
import tkinter as tk
from pathlib import Path
import weakref

# ---------- 色板（与 Demo :root 完全一致） ----------
BG = "#F5F6FA"
CARD = "#FFFFFF"
LINE = "#EEF0F5"
LINE2 = "#F4F5FA"
TEXT = "#16181D"
T2 = "#5B6172"
T3 = "#8A90A2"
T4 = "#A8ADBC"
PRIMARY = "#6C5CE7"
PRIMARY_D = "#5A48D6"
PRIMARY_SOFT = "#F3F0FF"
PRIMARY_LINE = "#DCD6FF"
ORANGE = "#FF7A00"
ORANGE_D = "#E86E00"
ORANGE_SOFT = "#FFF4EA"
GREEN = "#1FA971"
GREEN_SOFT = "#EAF8F2"
RED = "#D92D20"
RED_SOFT = "#FEF3F2"
WARN = "#B45309"
WARN_SOFT = "#FFF7ED"
HEAD_BG = "#EEF0F4"
HEAD_FG = "#374151"

# 兼容旧引用
BORDER = LINE
SHADOW = "#ECEEF5"
TEXT2 = T2
TEXT3 = T3
TEXT4 = T4
DANGER = RED
DANGER_SOFT = RED_SOFT
WARN_SOFT2 = WARN_SOFT
PRIMARY_HOVER = PRIMARY_D
ORANGE_HOVER = ORANGE_D
SIDEBAR = CARD
SIDEBAR_ACTIVE = PRIMARY_SOFT

# 步骤条几何：全卡 113 = 上下留白 12×2 + 边框 1×2 + 格高 87
STEP_H = 113          # 步骤条整卡高度
STEP_CELL_H = 87      # 单格高度（浅紫高亮块）
STEP_CIRCLE = 30      # 数字圆直径
STEP_PAD_Y = 12       # 卡内上下留白
STEP_PAD_X = 8        # 卡内左右留白

FONT = "Microsoft YaHei UI"
MONO = "Consolas"

# 兼容旧引用（字号按 px 给）
F_TITLE = (FONT, 16, "bold")
F_H2 = (FONT, 12, "bold")
F_BODY = (FONT, 10)
F_SMALL = (FONT, 9)
F_MONO = (MONO, 9)


def f(px: float, weight: str = "") -> tuple:
    """CSS px → Tk 字体（负数字号 = 像素高度）。"""
    size = -max(1, int(round(px)))
    return (FONT, size, weight) if weight else (FONT, size)


def fm(px: float, weight: str = "") -> tuple:
    return (MONO, -max(1, int(round(px))), weight) if weight else (MONO, -max(1, int(round(px))))


def _mix(c1: str, c2: str, t: float) -> str:
    """两色线性混合，t=0 → c1，t=1 → c2（用来模拟半透明）。"""
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02X%02X%02X" % tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


_MEASURE_CACHE_MAX = 4096
_MEASURE_CACHE: "weakref.WeakKeyDictionary[tk.Misc, dict[tuple[str, object], int]]" = weakref.WeakKeyDictionary()


def text_w(text: str, font) -> int:
    root = tk._get_default_root("measure text")
    return _measure(root, text, font)


def _measure(owner, text, font) -> int:
    # 本界面的字体按像素指定。按 Tk 根对象弱键缓存，销毁即整表释放，绝不强引用 tkapp。
    if isinstance(owner, tk.Misc):
        cache = _MEASURE_CACHE.get(owner)
        if cache is None:
            cache = {}
            _MEASURE_CACHE[owner] = cache
        key = (text, font)
        try:
            hit = cache.get(key)
        except TypeError:
            hit = None
            key = None
        if hit is not None:
            return hit
        val = int(owner.tk.call("font", "measure", font, text))
        if key is not None:
            if len(cache) >= _MEASURE_CACHE_MAX:
                cache.clear()
            cache[key] = val
        return val
    # 若直接传入不支持 weakref 的底层 _tkinter.tkapp，绝不挂到模块级强引用缓存。
    return int(owner.call("font", "measure", font, text))


def icon_path() -> "Path | None":
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    for p in (base / "assets" / "app.ico",
              Path(__file__).resolve().parents[1] / "assets" / "app.ico"):
        if p.is_file():
            return p
    return None


def apply_icon(win) -> None:
    try:
        p = icon_path()
    except Exception:
        return
    if p is None:
        return
    icon_str = str(p)
    try:
        win.iconbitmap(icon_str)
    except Exception:
        pass
    try:
        if not getattr(win, "_icon_watch", False):
            win._icon_watch = True
            win._icon_watch_job = None
            try:
                win_ref = weakref.ref(win)
            except TypeError:
                return

            def cancel_watch(e=None):
                w = win_ref()
                if w is None:
                    return
                if e is not None and getattr(e, "widget", None) is not w:
                    return
                job = getattr(w, "_icon_watch_job", None)
                w._icon_watch_job = None
                if job is not None and hasattr(w, "after_cancel"):
                    try:
                        w.after_cancel(job)
                    except Exception:
                        pass

            if hasattr(win, "bind"):
                try:
                    win.bind("<Destroy>", cancel_watch, add="+")
                except Exception:
                    pass

            def tick():
                w = win_ref()
                if w is None:
                    return
                w._icon_watch_job = None
                if not _alive(w):
                    return
                try:
                    for child in w.winfo_children():
                        if not isinstance(child, tk.Toplevel) or not _alive(child):
                            continue
                        try:
                            if child.overrideredirect():
                                continue
                        except Exception:
                            continue
                        if getattr(child, "_icon_applied", False):
                            continue
                        try:
                            child.iconbitmap(icon_str)
                            child._icon_applied = True
                        except Exception:
                            pass
                except Exception:
                    pass
                if _alive(w):
                    try:
                        w._icon_watch_job = w.after(1500, tick)
                    except Exception:
                        w._icon_watch_job = None

            win._icon_watch_job = win.after(500, tick)
    except Exception:
        pass


def apply_ttk_style(root: tk.Misc) -> None:
    """只为偶尔用到的 ttk 控件（Combobox/Progressbar）配一次主题。"""
    from tkinter import ttk
    st = ttk.Style(root)
    try:
        st.theme_use("clam")
    except tk.TclError:
        pass
    st.configure(".", background=BG, foreground=TEXT, font=f(13),
                 bordercolor=LINE, lightcolor=LINE, darkcolor=LINE)
    st.configure("TCombobox", fieldbackground=CARD, background=CARD, foreground=T2,
                 arrowcolor=T3, padding=3)
    st.map("TCombobox", fieldbackground=[("readonly", CARD)])
    st.configure("TProgressbar", background=PRIMARY, troughcolor="#EEF0F6",
                 borderwidth=0, thickness=4)


def round_rect(cv: tk.Canvas, x1, y1, x2, y2, r, **kw):
    """圆角矩形（smooth polygon 近似）。"""
    r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return cv.create_polygon(pts, smooth=True, **kw)


def _alive(widget) -> bool:
    """安全判断 Tk 组件是否仍存活（销毁途中 winfo_exists 可能返回 0 或抛 TclError/RuntimeError）。"""
    if widget is None:
        return False
    try:
        return bool(widget.winfo_exists())
    except (tk.TclError, RuntimeError, AttributeError):
        return False


# ---------------------------------------------------------------- 卡片
class Card(tk.Frame):
    """白色圆角卡片：Canvas 画底，内容放进 `body`（透明感的同色 Frame）。"""

    def __init__(self, master, radius: int = 16, bg: str = BG, fill: str = CARD,
                 shadow: bool = True, pad: int = 0, border: str = None, fit_content: bool = False, **kw):
        super().__init__(master, bg=bg, highlightthickness=0, bd=0, **kw)
        self._r, self._fill, self._shadow, self._pad = radius, fill, shadow, pad
        self._border = border or (LINE if fill == CARD else fill)
        self._cv = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self._cv.place(x=0, y=0, relwidth=1, relheight=1)
        self.body = tk.Frame(self, bg=fill)
        self._win = None
        if fit_content:
            # 浮层高度由子控件向上传递。不能用固定高度的 Canvas window，
            # 否则新增一行说明或按钮时，body 没有 Configure 事件来更新外框。
            self.body.pack(fill="both", expand=True, padx=pad + 1, pady=pad + 1)
        else:
            self._win = self._cv.create_window(0, 0, window=self.body, anchor="nw")
        self.bind("<Configure>", self._on_cfg)
        # Card 的内容放在 canvas window 里，不会参与几何请求 → 让它按内容高度自报高度
        self._syncing = False
        if not fit_content:
            self.body.bind("<Configure>", self._sync_req)

    def _sync_req(self, _e=None):
        if self._syncing:
            return
        if not (_alive(self) and _alive(self.body)):
            return
        self._syncing = True
        try:
            rh = self.body.winfo_reqheight() + self._pad * 2 + 2
            try:
                cur = int(self.cget("height") or 0)
            except Exception:
                cur = 0
            if rh > 4 and abs(rh - cur) > 1:
                self.configure(height=rh)
        except tk.TclError:
            pass
        finally:
            self._syncing = False

    def set_fill(self, fill: str, border: str | None = None) -> None:
        """换底色（结论卡绿/紫切换用）。"""
        self._fill = fill
        self._border = border or fill
        if not _alive(self):
            return
        if _alive(self.body):
            try:
                self.body.configure(bg=fill)
            except tk.TclError:
                pass
        self._on_cfg()

    def _on_cfg(self, _e=None):
        if not (_alive(self) and _alive(self._cv)):
            return
        try:
            w, h = self.winfo_width(), self.winfo_height()
            if w < 4 or h < 4:
                return
            self._cv.delete("shape")
            if self._shadow:
                # CSS 0 4px 16px rgba(23,25,45,.05)：Tk 没有模糊，用两层极淡的偏移近似
                round_rect(self._cv, 3, 4, w - 2, h, self._r + 1,
                           fill="#F4F5FA", outline="", tags=("shape",))
                round_rect(self._cv, 2, 2, w - 2, h - 1, self._r,
                           fill="#FAFAFD", outline="", tags=("shape",))
            round_rect(self._cv, 0, 0, w - 1, h - 1, self._r, fill=self._fill,
                       outline=self._border, tags=("shape",))
            self._cv.tag_lower("shape")
            if self._win is None or not _alive(self.body):
                return
            p = self._pad + 1
            self._cv.coords(self._win, p, p)
            # 卡片外框正好 w×h，内容区 = w-2 / h-2（1px 边框）
            self._cv.itemconfigure(self._win, width=max(1, w - 2 * p),
                                   height=max(1, h - 2 * p))
        except (tk.TclError, RuntimeError):
            return

    def destroy(self):
        try:
            super().destroy()
        finally:
            self._cv = None
            self.body = None
            self._win = None


# ---------------------------------------------------------------- 按钮
class Btn(tk.Canvas):
    """胶囊按钮。kind: default / primary / accent / ghost；size: md / sm / lg。"""

    SIZES = {"md": (34, 15, 13, ""), "sm": (28, 11, 12, ""), "lg": (42, 24, 14, "bold")}
    KIND = {
        "default": (CARD, LINE, "#3F4454", "#FAFAFE", "#E2E4EF"),
        "primary": (PRIMARY, PRIMARY, "#FFFFFF", PRIMARY_D, PRIMARY_D),
        "accent": (ORANGE, ORANGE, "#FFFFFF", ORANGE_D, ORANGE_D),
        "ghost": (CARD, "", T3, "#F6F7FA", ""),
    }

    def __init__(self, master, text: str, command=None, kind: str = "default",
                 size: str = "md", bg: str = CARD, pad: int | None = None,
                 padx: int | None = None, **kw):
        h, px, fs, wt = self.SIZES[size]
        self._h, self._font = h, f(fs, wt)
        self._pad = pad if pad is not None else (px if padx is None else padx)
        self._bg = bg
        w = text_w(text, self._font) + self._pad * 2
        super().__init__(master, bg=bg, highlightthickness=0, bd=0,
                         width=w + 2, height=h + 2, **kw)
        self._text, self._cmd, self._kind = text, command, kind
        self._enabled, self._hover = True, False
        self.bind("<Configure>", lambda e: self._draw() if e.widget is self else None)
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        self.bind("<Button-1>", self._click)
        self.configure(cursor="hand2")

    def _draw(self):
        if not _alive(self):
            return
        try:
            self.delete("all")
            fill, line, fg, hfill, hline = self.KIND[self._kind]
            if self._hover and self._enabled:
                fill, line = hfill, hline or hfill
            if not self._enabled:
                fill = _mix(fill, CARD, 0.45) if fill != CARD else "#F7F7FA"
                fg = _mix(fg, CARD, 0.55)
            W = self.winfo_width() or (text_w(self._text, self._font) + self._pad * 2 + 2)
            H = self._h
            x1, y1, x2, y2 = 1, 1, max(3, W - 1), H
            r = (y2 - y1) / 2
            if self._kind in ("primary", "accent") and self._enabled:
                glow = "#E4DEFF" if self._kind == "primary" else "#FFE3CC"
                round_rect(self, x1, y1 + 2, x2, y2 + 2, r, fill=glow, outline=glow)
            round_rect(self, x1, y1, x2, y2, r, fill=fill,
                       outline=(line if self._kind in ("default", "ghost") and line else ""))
            self.create_text((x1 + x2) / 2, (y1 + y2) / 2, text=self._text, fill=fg,
                             font=self._font)
        except tk.TclError:
            return

    def _enter(self, _e=None):
        self._hover = True
        self._draw()

    def _leave(self, _e=None):
        self._hover = False
        self._draw()

    def _click(self, _e=None):
        if self._enabled and self._cmd:
            self._cmd()

    # ---- 兼容 ttk.Button / 旧 Pill 的用法 ----
    def state(self, specs):
        for s in specs:
            if s == "disabled":
                self._enabled = False
            elif s == "!disabled":
                self._enabled = True
        if not _alive(self):
            return
        try:
            self.configure(cursor="hand2" if self._enabled else "arrow")
        except tk.TclError:
            return
        self._draw()

    def set_text(self, text: str):
        self._text = text
        if not _alive(self):
            return
        try:
            self.configure(width=text_w(text, self._font) + self._pad * 2 + 2)
        except tk.TclError:
            return
        self._draw()

    def set_kind(self, kind: str):
        self._kind = kind
        self._draw()

    def set_command(self, command):
        self._cmd = command


class Pill(Btn):
    """旧名字（外部代码/历史写法还在用）。"""


# ---------------------------------------------------------------- 胶囊
class Chip(tk.Canvas):
    """状态胶囊 / 平台胶囊。kind: plain / ok / bad / on / na / warn。"""

    PAL = {
        "plain": (CARD, LINE, T2, None),
        "ok": (CARD, LINE, T2, GREEN),
        "bad": (WARN_SOFT, "#F5E1CC", WARN, ORANGE),
        "on": (PRIMARY_SOFT, PRIMARY_LINE, PRIMARY, PRIMARY),
        "na": ("#F6F7FA", "#F0F1F6", "#B9BDC9", None),
        "warn": (WARN_SOFT, "#F6E3CE", WARN, None),
        "green": (GREEN_SOFT, "#C9EEDF", "#12795A", None),
        "purple": (PRIMARY_SOFT, PRIMARY_LINE, PRIMARY, None),
    }

    def __init__(self, master, text: str = "", kind: str = "plain", h: int = 30,
                 fs: float = 12, dot: bool = False, bg: str = CARD, padx: int = 11,
                 command=None, copy_handler=None, **kw):
        self._fs = f(fs)
        w = text_w(text, self._fs) + padx * 2 + (13 if dot else 0)
        if copy_handler is not None:
            kw.setdefault("selectbackground", "#CFE2FF")
            kw.setdefault("selectforeground", TEXT)
            kw.setdefault("selectborderwidth", 0)
        super().__init__(master, bg=bg, highlightthickness=0, bd=0, width=w,
                         height=h, **kw)
        self._text, self._kind, self._h = text, kind, h
        self._dot, self._padx, self._cmd = dot, padx, command
        self._copy_handler = copy_handler
        self._text_id: int | None = None
        self._hover = False
        self._drag_xy: tuple[int, int] | None = None
        self._drag_anchor: int = 0
        self._dragging = False
        self._menu: tk.Menu | None = None
        self.bind("<Configure>", lambda e: self._draw())
        if command:
            self.configure(cursor="hand2")
            self.bind("<Button-1>", lambda e: self._cmd())
            self.bind("<Enter>", self._enter)
            self.bind("<Leave>", self._leave)
        elif copy_handler is not None:
            self.configure(cursor="xterm")
            self.bind("<ButtonPress-1>", self._copy_press)
            self.bind("<B1-Motion>", self._copy_drag)
            self.bind("<ButtonRelease-1>", self._copy_release)
            self.bind("<Button-3>", self._copy_right_click)
            self.bind("<Control-c>", self._copy_shortcut)
            self.bind("<Control-C>", self._copy_shortcut)

    def text(self) -> str:
        return self._text

    def _enter(self, _e=None):
        self._hover = True
        self._draw()

    def _leave(self, _e=None):
        self._hover = False
        self._draw()

    def _draw(self):
        if not _alive(self):
            return
        try:
            self.delete("all")
            self._text_id = None
            fill, line, fg, dotc = self.PAL[self._kind]
            W = self.winfo_width() or (text_w(self._text, self._fs) + self._padx * 2)
            H = self._h
            round_rect(self, 1, 1, max(3, W - 1), H - 1, (H - 2) / 2, fill=fill, outline=line)
            x = self._padx
            cy = H / 2
            if self._dot and dotc:
                self.create_oval(x, cy - 3.5, x + 7, cy + 3.5, fill=dotc, outline=dotc)
                x += 13
            self._text_id = self.create_text(x, cy, text=self._text, anchor="w",
                                             fill=fg, font=self._fs, tags=("chip_text",))
        except tk.TclError:
            return

    def get_selected_text(self) -> str:
        try:
            item = self.select_item()
            if not item:
                return ""
            txt = self.itemcget(item, "text")
            if not txt:
                return ""
            first = self.index(item, "sel.first")
            last = self.index(item, "sel.last")
            if first > last or first >= len(txt):
                return ""
            return txt[first:min(last + 1, len(txt))]
        except tk.TclError:
            return ""

    def _copy_press(self, e):
        if self._text_id is None:
            return
        self._drag_xy = (e.x, e.y)
        self._dragging = False
        try:
            self.select_clear()
            self._drag_anchor = self.index(self._text_id, f"@{int(e.x)},{int(e.y)}")
            self.focus_set()
        except tk.TclError:
            self._drag_anchor = 0

    def _copy_drag(self, e):
        if self._text_id is None or self._drag_xy is None:
            return
        if not self._dragging and abs(e.x - self._drag_xy[0]) < 3 and abs(e.y - self._drag_xy[1]) < 3:
            return
        self._dragging = True
        try:
            txt = self.itemcget(self._text_id, "text")
            if not txt:
                return
            cur = self.index(self._text_id, f"@{int(e.x)},{int(e.y)}")
            if cur >= self._drag_anchor:
                if self._drag_anchor >= len(txt):
                    self.select_clear()
                    return
                self.select_from(self._text_id, self._drag_anchor)
                self.select_to(self._text_id, min(cur, len(txt) - 1))
            else:
                self.select_from(self._text_id, self._drag_anchor)
                self.select_to(self._text_id, cur)
        except tk.TclError:
            pass

    def _copy_release(self, _e=None):
        was_drag = self._dragging
        self._drag_xy = None
        self._dragging = False
        if was_drag:
            return
        if self._text_id is not None and self._text:
            try:
                self.select_from(self._text_id, 0)
                self.select_to(self._text_id, len(self._text) - 1)
            except tk.TclError:
                pass
        if self._copy_handler is not None and self._text:
            self._copy_handler(self._text, "统计")

    def _copy_shortcut(self, _e=None):
        if self._copy_handler is None:
            return None
        val = self.get_selected_text() or self._text
        if val:
            self._copy_handler(val, "")
            return "break"
        return None

    def build_copy_menu(self) -> tk.Menu:
        if self._menu is not None:
            try:
                self._menu.destroy()
            except tk.TclError:
                pass
        menu = tk.Menu(self, tearoff=0)
        sel = self.get_selected_text()
        if sel and sel != self._text and self._copy_handler is not None:
            menu.add_command(label="复制选中文字",
                             command=lambda t=sel: self._copy_handler(t, ""))
        if self._text and self._copy_handler is not None:
            menu.add_command(label="复制统计文字",
                             command=lambda t=self._text: self._copy_handler(t, "统计"))
        self._menu = menu
        return menu

    def _copy_right_click(self, e):
        if self._copy_handler is None or not self._text:
            return
        menu = self.build_copy_menu()
        try:
            menu.tk_popup(e.x_root, e.y_root)
        except tk.TclError:
            pass
        finally:
            try:
                menu.grab_release()
            except tk.TclError:
                pass

    def set(self, text: str = None, kind: str = None):
        if text is not None:
            self._text = text
        if kind is not None:
            self._kind = kind
        if not _alive(self):
            return
        try:
            self.configure(width=text_w(self._text, self._fs) + self._padx * 2
                           + (13 if self._dot else 0))
        except tk.TclError:
            return
        self._draw()


# ---------------------------------------------------------------- 勾选框
class Check(tk.Canvas):
    """15×15 圆角勾选框 + 文字（对应 .chk）。"""

    def __init__(self, master, text: str, value: bool = True, command=None,
                 bg: str = CARD, fs: float = 12.5, **kw):
        self._font = f(fs)
        w = 15 + 6 + text_w(text, self._font)
        super().__init__(master, bg=bg, highlightthickness=0, bd=0, width=w, height=20, **kw)
        self._on, self._text, self._cmd = bool(value), text, command
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Button-1>", self._click)
        self.configure(cursor="hand2")

    def _draw(self):
        if not _alive(self):
            return
        try:
            self.delete("all")
            if self._on:
                round_rect(self, 0, 2, 15, 17, 4, fill=PRIMARY, outline=PRIMARY)
                self.create_text(7.5, 9.5, text="✓", fill="#FFFFFF", font=f(9, "bold"))
            else:
                round_rect(self, 0.5, 2.5, 14.5, 16.5, 4, fill=CARD, outline="#D6D9E4")
            self.create_text(21, 10, text=self._text, anchor="w", fill=T2, font=self._font)
        except tk.TclError:
            return

    def _click(self, _e=None):
        self._on = not self._on
        self._draw()
        if self._cmd:
            self._cmd(self._on)

    def get(self) -> bool:
        return self._on

    def set(self, v: bool):
        self._on = bool(v)
        self._draw()


# ---------------------------------------------------------------- 开关
class Switch(tk.Canvas):
    def __init__(self, master, text: str, value: bool = True, command=None,
                 bg: str = CARD, **kw):
        self._font = f(12.5)
        w = 34 + 7 + text_w(text, self._font)
        super().__init__(master, bg=bg, highlightthickness=0, bd=0, width=w, height=20, **kw)
        self._on, self._text, self._cmd = bool(value), text, command
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Button-1>", self._click)
        self.configure(cursor="hand2")

    def _draw(self):
        if not _alive(self):
            return
        try:
            self.delete("all")
            fill = PRIMARY if self._on else "#DDE0EA"
            round_rect(self, 0, 1, 34, 19, 9, fill=fill, outline=fill)
            cx = 17 if self._on else 2
            self.create_oval(cx, 2, cx + 15, 17, fill="#FFFFFF", outline="#E3E5EE")
            self.create_text(41, 10, text=self._text, anchor="w", fill=T2, font=self._font)
        except tk.TclError:
            return

    def _click(self, _e=None):
        self._on = not self._on
        self._draw()
        if self._cmd:
            self._cmd(self._on)

    def get(self) -> bool:
        return self._on

    def set(self, v: bool):
        self._on = bool(v)
        self._draw()


# ---------------------------------------------------------------- 大步骤条
class StepBar(tk.Canvas):
    """113px 卡片里的 7 格步骤条：圆 30 + 步骤名 17 + 状态行 13，格高 87。"""

    TITLES = ["确认环境", "更新对照表", "导入素材", "定日期和条数",
              "检查标题正文", "核对发布内容", "点发布"]

    def __init__(self, master, command=None, **kw):
        kw.setdefault("height", STEP_CELL_H)
        super().__init__(master, bg=CARD, highlightthickness=0, bd=0, **kw)
        self._cmd = command
        self._step = 1
        self._done: dict[int, bool] = {}
        self._skip: dict[int, bool] = {}
        self._cells: list[tuple[float, float, int]] = []
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Button-1>", self._click)
        self.configure(cursor="hand2")

    def update_state(self, step: int, done: dict, skip: dict) -> None:
        self._step, self._done, self._skip = step, dict(done), dict(skip)
        self._draw()

    def _draw(self):
        if not _alive(self):
            return
        try:
            self.delete("all")
            W, H = self.winfo_width(), self.winfo_height()
            if W < 50 or H < 20:
                return
            # 格内纵向：留白8 + 圆30 + 5 + 名17 + 5 + 状态13 + 留白9 = 87
            r = STEP_CIRCLE / 2 - 0.5   # Tk 的 oval 含端点，减 0.5 才是整 30px
            cy = 9 + r                      # 圆心（相对格顶）
            ty = 9 + STEP_CIRCLE + 5 + 5.5  # 步骤名中线（对齐 Demo 的 17px 行盒）
            sy = ty + 8.5 + 5 + 6.5         # 状态行中线（对齐 Demo 的 13px 行盒）
            cell = (W - 16 - 6 * 12) / 7
            self._cells = []
            x = 8.0
            for i in range(7):
                n = i + 1
                on = (n == self._step)
                skip = bool(self._skip.get(n)) and not on
                done = bool(self._done.get(n)) and not on and not skip
                if on:
                    round_rect(self, x + 1, 0, x + cell - 1, H, 14,
                               fill=PRIMARY_SOFT, outline="")
                cx = x + cell / 2
                if on:
                    self.create_oval(cx - r, cy - r, cx + r, cy + r, fill=PRIMARY, outline="")
                    num, nfg = str(n), "#FFFFFF"
                elif done:
                    self.create_oval(cx - r, cy - r, cx + r, cy + r, fill=GREEN, outline="")
                    num, nfg = "✓", "#FFFFFF"
                elif skip:
                    self.create_oval(cx - r, cy - r, cx + r, cy + r, fill="#F4F5F9",
                                     outline="#E3E5EE", dash=(3, 3), width=2)
                    num, nfg = str(n), "#B4B9C7"
                else:
                    self.create_oval(cx - r, cy - r, cx + r, cy + r, fill=CARD,
                                     outline="#E6E8F1", width=2)
                    num, nfg = str(n), T3
                self.create_text(cx, cy, text=num, fill=nfg, font=f(13, "bold"))

                tfg = PRIMARY if on else T2
                self.create_text(cx, ty, text=self.TITLES[i], fill=tfg,
                                 font=f(12.5, "bold" if (on or done) else ""))
                stt = "进行中" if on else ("已完成" if done else ("已跳过" if skip else "待做"))
                sfg = PRIMARY if on else (GREEN if done else T4)
                self.create_text(cx, sy, text=stt, fill=sfg, font=f(10.5))
                self._cells.append((x, x + cell, n))
                x += cell
                if i < 6:
                    self.create_text(x + 6, cy - 2, text="›", fill="#D3D6E2", font=f(13))
                    x += 12
        except tk.TclError:
            return

    def _click(self, e):
        for x1, x2, n in self._cells:
            if x1 <= e.x <= x2 and self._cmd:
                self._cmd(n)
                return


# ---------------------------------------------------------------- 表头
class ListHead(tk.Canvas):
    """列表表头：圆角 9 的浅灰条，列宽与行完全一致。"""

    def __init__(self, master, cols: list[tuple[str, int]], h: int = 32,
                 bg: str = CARD, padx: int = 14, gap: int = 8,
                 copy_handler=None, **kw):
        if copy_handler is not None:
            kw.setdefault("selectbackground", "#CFE2FF")
            kw.setdefault("selectforeground", TEXT)
            kw.setdefault("selectborderwidth", 0)
        super().__init__(master, bg=bg, highlightthickness=0, bd=0, height=h, **kw)
        self._cols, self._pad, self._gap, self._labels = cols, padx, gap, []
        self._text_items: dict[int, tuple[str, float, float]] = {}
        self._copy_handler = copy_handler
        self._press_item: int | None = None
        self._drag_xy: tuple[int, int] | None = None
        self._drag_anchor: int = 0
        self._dragging = False
        self._active_item: int | None = None
        self._menu: tk.Menu | None = None
        self.bind("<Configure>", lambda e: self._draw())
        if copy_handler is not None:
            self.bind("<Motion>", self._on_motion)
            self.bind("<ButtonPress-1>", self._on_press)
            self.bind("<B1-Motion>", self._on_drag)
            self.bind("<ButtonRelease-1>", self._on_release)
            self.bind("<Button-3>", self._on_right_click)
            self.bind("<Control-c>", self._on_copy_shortcut)
            self.bind("<Control-C>", self._on_copy_shortcut)

    def _draw(self):
        if not _alive(self):
            return
        try:
            self.delete("all")
            self._labels = []
            self._text_items = {}
            self._active_item = None
            self._press_item = None
            self._drag_xy = None
            self._dragging = False
            W, H = self.winfo_width(), self.winfo_height()
            if W < 20:
                return
            round_rect(self, 0, 0, W, H, 9, fill=HEAD_BG, outline="")
            n = len(self._cols)
            fixed = sum(w for _t, w in self._cols if w)
            avail = W - self._pad * 2 - fixed - self._gap * (n - 1)
            auto_w = max(60, avail)
            x = self._pad
            for text, w in self._cols:
                ww = w or auto_w
                tid = self.create_text(x, H / 2, text=text, anchor="w", fill=HEAD_FG,
                                       font=f(11, "bold"), tags=("head_text",))
                self._labels.append((text, x, ww))
                self._text_items[tid] = (text, x, x + ww)
                x += ww + self._gap
        except tk.TclError:
            return

    def _hit_text_item(self, x: float, y: float) -> int | None:
        for tid, (_text, x1, x2) in self._text_items.items():
            try:
                bb = self.bbox(tid)
            except tk.TclError:
                bb = None
            if bb is not None:
                if bb[0] - 4 <= x <= bb[2] + 6 and bb[1] - 4 <= y <= bb[3] + 4:
                    return tid
            elif x1 <= x <= x2:
                return tid
        return None

    def get_selected_text(self) -> str:
        try:
            item = self.select_item()
            if not item:
                return ""
            txt = self.itemcget(item, "text")
            if not txt:
                return ""
            first = self.index(item, "sel.first")
            last = self.index(item, "sel.last")
            if first > last or first >= len(txt):
                return ""
            return txt[first:min(last + 1, len(txt))]
        except tk.TclError:
            return ""

    def _on_motion(self, e):
        hit = self._hit_text_item(e.x, e.y)
        try:
            self.configure(cursor="xterm" if hit is not None else "")
        except tk.TclError:
            pass

    def _on_press(self, e):
        hit = self._hit_text_item(e.x, e.y)
        self._press_item = hit
        self._active_item = hit
        self._drag_xy = (e.x, e.y) if hit is not None else None
        self._dragging = False
        try:
            self.select_clear()
        except tk.TclError:
            pass
        if hit is not None:
            try:
                self._drag_anchor = self.index(hit, f"@{int(e.x)},{int(e.y)}")
                self.focus_set()
            except tk.TclError:
                self._drag_anchor = 0

    def _on_drag(self, e):
        if self._press_item is None or self._drag_xy is None:
            return
        if not self._dragging and abs(e.x - self._drag_xy[0]) < 3 and abs(e.y - self._drag_xy[1]) < 3:
            return
        self._dragging = True
        try:
            txt = self.itemcget(self._press_item, "text")
            if not txt:
                return
            cur = self.index(self._press_item, f"@{int(e.x)},{int(e.y)}")
            if cur >= self._drag_anchor:
                if self._drag_anchor >= len(txt):
                    self.select_clear()
                    return
                self.select_from(self._press_item, self._drag_anchor)
                self.select_to(self._press_item, min(cur, len(txt) - 1))
            else:
                self.select_from(self._press_item, self._drag_anchor)
                self.select_to(self._press_item, cur)
        except tk.TclError:
            pass

    def _on_release(self, _e=None):
        item = self._press_item
        was_drag = self._dragging
        self._press_item = None
        self._drag_xy = None
        self._dragging = False
        if was_drag or item is None:
            return
        meta = self._text_items.get(item)
        if not meta:
            return
        text = meta[0]
        if text:
            try:
                self.select_from(item, 0)
                self.select_to(item, len(text) - 1)
            except tk.TclError:
                pass
            if self._copy_handler is not None:
                self._copy_handler(text, "表头")

    def _on_copy_shortcut(self, _e=None):
        if self._copy_handler is None:
            return None
        val = self.get_selected_text()
        if not val and self._active_item in self._text_items:
            val = self._text_items[self._active_item][0]
        if val:
            self._copy_handler(val, "")
            return "break"
        return None

    def build_copy_menu(self, hit_item: int | None = None) -> tk.Menu:
        if self._menu is not None:
            try:
                self._menu.destroy()
            except tk.TclError:
                pass
        menu = tk.Menu(self, tearoff=0)
        sel = self.get_selected_text()
        if sel and self._copy_handler is not None:
            menu.add_command(label="复制选中文字",
                             command=lambda t=sel: self._copy_handler(t, ""))
        if hit_item in self._text_items and self._copy_handler is not None:
            col_txt = self._text_items[hit_item][0]
            menu.add_command(label=f"复制列标题（{col_txt}）",
                             command=lambda t=col_txt: self._copy_handler(t, "表头"))
        all_cols = "\t".join(t for t, _w in self._cols if t)
        if all_cols and self._copy_handler is not None:
            menu.add_command(label="复制全部表头",
                             command=lambda t=all_cols: self._copy_handler(t, "全部表头"))
        self._menu = menu
        return menu

    def _on_right_click(self, e):
        if self._copy_handler is None:
            return
        hit = self._hit_text_item(e.x, e.y)
        menu = self.build_copy_menu(hit_item=hit)
        try:
            menu.tk_popup(e.x_root, e.y_root)
        except tk.TclError:
            pass
        finally:
            try:
                menu.grab_release()
            except tk.TclError:
                pass


# ---------------------------------------------------------------- 滚动容器
_VSCROLL_INSTANCES: "weakref.WeakSet[VScroll]" = weakref.WeakSet()


def _dispatch_vscroll_wheel(e):
    for inst in list(_VSCROLL_INSTANCES):
        if _alive(inst) and _alive(getattr(inst, "canvas", None)):
            inst._wheel_any(e)
        else:
            _VSCROLL_INSTANCES.discard(inst)


class VScroll(tk.Frame):
    """Canvas + 内层 Frame 的竖向滚动区；内容不满时不画滚动条（与浏览器一致）。"""

    def __init__(self, master, bg: str = CARD, track: int = 9, **kw):
        super().__init__(master, bg=bg, highlightthickness=0, bd=0, **kw)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.canvas.pack(side="left", fill="both", expand=True)
        self._track = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0, width=track)
        self._track.pack(side="right", fill="y")
        self._track_w = track
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self._sync())
        self.canvas.bind("<Configure>", self._on_cfg)
        self.canvas.bind("<MouseWheel>", self.scroll)
        self._track_job = None
        self._track.bind("<Button-1>", self._track_click)
        self._track.bind("<B1-Motion>", self._track_click)
        # 滚轮：按根窗口仅注册一次全局分发器 + WeakSet 管理实例，避免反复创建/销毁泄漏回调。
        _VSCROLL_INSTANCES.add(self)
        self._ensure_wheel_dispatcher()
        self.bind("<Destroy>", self._on_destroy_event, add="+")

    def _ensure_wheel_dispatcher(self):
        try:
            root = self._root()
        except Exception:
            return
        if getattr(root, "_vscroll_wheel_bound", False):
            return
        try:
            root.bind_all("<MouseWheel>", _dispatch_vscroll_wheel, add="+")
            root._vscroll_wheel_bound = True
        except Exception:
            pass

    def _on_destroy_event(self, e=None):
        if e is not None and getattr(e, "widget", None) is not self:
            return
        _VSCROLL_INSTANCES.discard(self)
        if self._track_job:
            try:
                self.after_cancel(self._track_job)
            except Exception:
                pass
            self._track_job = None

    def _on_cfg(self, e=None):
        if e is None or not (_alive(self) and _alive(self.canvas) and _alive(self.inner)):
            return
        try:
            self.canvas.itemconfigure(self._win, width=e.width)
        except (tk.TclError, RuntimeError, AttributeError):
            return
        self._sync()

    def _sync(self):
        """内容变化时只更新 scrollregion；滚动条重画合并到 idle，避免逐行刷新。"""
        if not (_alive(self) and _alive(self.canvas)):
            return
        try:
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        except Exception:
            return
        if not self._track_job:
            try:
                self._track_job = self.after_idle(self._after_sync)
            except (tk.TclError, RuntimeError):
                self._track_job = None

    def _after_sync(self):
        self._track_job = None
        self._draw_track()

    def destroy(self):
        _VSCROLL_INSTANCES.discard(self)
        if self._track_job:
            try:
                self.after_cancel(self._track_job)
            except Exception:
                pass
            self._track_job = None
        try:
            super().destroy()
        finally:
            self.canvas = None
            self._track = None
            self.inner = None
            self._win = None

    def _draw_track(self):
        t = self._track
        if not (_alive(self) and _alive(t) and _alive(self.canvas)):
            return
        try:
            t.delete("all")
            H = t.winfo_height()
            bbox = self.canvas.bbox("all")
            need = bool(bbox) and (bbox[3] - bbox[1]) > self.canvas.winfo_height() + 1
            if not need or H < 20:
                return
            first, last = self.canvas.yview()
            y1, y2 = first * H, last * H
            y2 = max(y2, y1 + 24)
            round_rect(t, 2, y1 + 1, self._track_w - 2, y2 - 1, 4,
                       fill="#DDE0EA", outline="")
        except (tk.TclError, RuntimeError):
            return

    def _track_click(self, e):
        if not (_alive(self) and _alive(self._track) and _alive(self.canvas)):
            return
        try:
            H = self._track.winfo_height() or 1
            frac = min(max(e.y / H, 0), 1)
            self.canvas.yview_moveto(max(0.0, min(1.0, frac - 0.1)))
        except tk.TclError:
            return
        self._draw_track()

    def scroll(self, e):
        if not (_alive(self) and _alive(self.canvas)):
            return
        try:
            self.canvas.yview_scroll(int(-e.delta / 120) * 2, "units")
        except tk.TclError:
            return
        self._draw_track()

    def _wheel_any(self, e):
        try:
            cv = self.canvas
            if not cv.winfo_exists():
                return
            x, y = cv.winfo_rootx(), cv.winfo_rooty()
            if not (x <= e.x_root < x + cv.winfo_width()
                    and y <= e.y_root < y + cv.winfo_height()):
                return                      # 指针不在本滚动区里
            wd = None
            try:
                wd = cv.winfo_containing(e.x_root, e.y_root)
            except Exception:
                pass
            if wd is not None:
                cls = wd.winfo_class()
                if cls in ("Listbox", "Treeview"):
                    return
                if cls == "Text":
                    # 正文框只有在内容真的超出高度时才自己滚；否则滚轮归页面
                    # （否则鼠标一放到正文上，整个列表就滚不动了）
                    try:
                        first, last = wd.yview()
                        if last - first < 0.999:
                            return
                    except Exception:
                        pass
            self.scroll(e)
        except Exception:
            pass

    def reset(self):
        """内容重建后回到顶部（否则第一行会被表头压住半截）。"""
        try:
            self.canvas.yview_moveto(0)
            self._sync()
        except Exception:
            pass

    def bind_wheel(self, widget):
        widget.bind("<MouseWheel>", self.scroll, add="+")


# ---------------------------------------------------------------- 日志框
class LogBox(tk.Frame):
    """浅底日志框（.logbox）：等宽 11.5px，✔ 绿 / ✘ 红 / 说明灰。"""

    def __init__(self, master, h: int = 152, bg_fill: str = "#FBFBFD", fs: float = 11.5,
                 **kw):
        super().__init__(master, bg=LINE2, highlightthickness=1,
                         highlightbackground=LINE2, bd=0, **kw)
        self.text = tk.Text(self, bg=bg_fill, fg=T2, font=fm(fs), relief="flat",
                            bd=0, highlightthickness=0, wrap="word",
                            padx=11, pady=4, spacing1=0, spacing3=0,
                            insertwidth=0, cursor="arrow")
        self.text.pack(fill="both", expand=True, padx=1, pady=1)
        self.text.tag_configure("ok", foreground=GREEN)
        self.text.tag_configure("no", foreground=RED)
        self.text.tag_configure("dim", foreground=T4)
        self.text.tag_configure("b", foreground=TEXT)
        self.text.configure(state="disabled")
        self.configure(height=h)

    # Text 兼容 API
    def insert(self, index, s: str, tags=()):
        if not (_alive(self) and _alive(self.text)):
            return
        self.text.configure(state="normal")
        self.text.insert(index, s, tags)
        self.text.configure(state="disabled")
        self.text.see("end")

    def delete(self, a, b=None):
        if not (_alive(self) and _alive(self.text)):
            return
        self.text.configure(state="normal")
        self.text.delete(a, b)
        self.text.configure(state="disabled")

    def get(self, a="1.0", b="end"):
        if not (_alive(self) and _alive(self.text)):
            return ""
        return self.text.get(a, b)

    def see(self, index="end"):
        if not (_alive(self) and _alive(self.text)):
            return
        try:
            self.text.see(index)
        except Exception:
            pass

    def line(self, msg: str, kind: str = "") -> None:
        if not (_alive(self) and _alive(self.text)):
            return
        self.insert("end", msg + "\n", (kind,) if kind else ())

    def destroy(self):
        try:
            super().destroy()
        finally:
            self.text = None


# ---------------------------------------------------------------- 弹窗
class Mask:
    """半透明黑底（覆盖父窗口），用于模态框背后压暗。"""

    def __init__(self, parent):
        self.top = tk.Toplevel(parent)
        self.top.overrideredirect(True)
        self.top.configure(bg="#0E1015")
        try:
            self.top.attributes("-alpha", 0.42)
        except Exception:
            pass
        self._place(parent)

    def _place(self, parent):
        try:
            root = parent.winfo_toplevel()
            self.top.geometry(f"{root.winfo_width() + 2}x{root.winfo_height() + 2}"
                              f"+{root.winfo_rootx() - 1}+{root.winfo_rooty() - 1}")
        except Exception:
            pass

    def destroy(self):
        top = getattr(self, "top", None)
        self.top = None
        if top is not None:
            try:
                top.withdraw()
            except Exception:
                pass
            try:
                top.destroy()
            except Exception:
                pass


class Modal(tk.Toplevel):
    """圆角白卡片弹窗（无系统标题栏）：可拖动、带柔和投影、可选黑底遮罩。

    pad 是卡片四周留给投影的边距：窗口尺寸 = 卡片 + 2*pad，卡片本身尺寸不变。
    """

    KEY = "#FF00FE"

    def __init__(self, parent, w: int, h: int, *, mask: bool = True,
                 title: str = "", subtitle: list[str] | None = None,
                 close_on_mask: bool = True, pad: int = 0):
        super().__init__(parent)
        self.withdraw()
        self.overrideredirect(True)
        self._pad = pad
        self._use_transparent = bool(pad > 0)
        bg_outer = self.KEY if self._use_transparent else CARD
        self.configure(bg=bg_outer)
        if self._use_transparent:
            try:
                self.attributes("-transparentcolor", self.KEY)
            except Exception:
                self._use_transparent = False
                bg_outer = CARD
                self.configure(bg=CARD)
        self._parent = parent
        self._cw, self._ch = w, h              # 卡片尺寸
        self._mw, self._mh = w + pad * 2, h + pad * 2
        self._drag = None
        self._draw_job = None
        self._closing = False
        self.mask = Mask(parent) if mask else None
        if self.mask is not None:
            try:
                if not parent.winfo_viewable():
                    self.mask.top.withdraw()
            except Exception:
                pass
        self.cv = tk.Canvas(self, bg=bg_outer, highlightthickness=0, bd=0)
        self.cv.pack(fill="both", expand=True)
        self.body = tk.Frame(self.cv, bg=CARD)
        self._win = self.cv.create_window(0, 0, window=self.body, anchor="nw")
        self.bind("<Configure>", lambda e: self._draw() if e.widget is self else None)
        self.bind("<Escape>", lambda e: self.close())
        if close_on_mask and self.mask:
            self.mask.top.bind("<Button-1>", lambda e: self.close())
        self.protocol("WM_DELETE_WINDOW", self.close)
        if title:
            self._build_head(title, subtitle or [])

    # ---- 拖动 ----
    def make_draggable(self, *widgets):
        for wd in widgets:
            wd.bind("<Button-1>", self._drag_start, add="+")
            wd.bind("<B1-Motion>", self._drag_move, add="+")
            wd.bind("<ButtonRelease-1>", self._drag_end, add="+")
            try:
                wd.configure(cursor="fleur")
            except Exception:
                pass

    def _drag_start(self, e):
        self._drag = (e.x_root - self.winfo_x(), e.y_root - self.winfo_y())

    def _drag_move(self, e):
        if not self._drag:
            return
        self.geometry(f"+{e.x_root - self._drag[0]}+{e.y_root - self._drag[1]}")

    def _drag_end(self, _e=None):
        self._drag = None

    # ---- 结构 ----
    def _build_head(self, title: str, lines: list[str]):
        head = tk.Frame(self.body, bg=CARD)
        head.pack(fill="x", padx=18, pady=(15, 0))
        trow = tk.Frame(head, bg=CARD)
        trow.pack(fill="x")
        tk.Label(trow, text=title, bg=CARD, fg=TEXT, font=f(15.5, "bold"),
                 anchor="w").pack(side="left")
        x = tk.Label(trow, text="✕", bg="#F6F7FA", fg=T2, font=f(13),
                     width=3, pady=4, cursor="hand2")
        x.pack(side="right")
        x.bind("<Button-1>", lambda e: self.close())
        for ln in lines:
            tk.Label(head, text=ln, bg=CARD, fg=T4, font=f(11.8), anchor="w",
                     justify="left", wraplength=self._cw - 60).pack(fill="x", pady=(4, 0))
        tk.Frame(self.body, bg=LINE2, height=1).pack(fill="x", pady=(12, 0))
        self.make_draggable(head, trow)

    # ---- 绘制 ----
    def _draw_scheduled(self):
        self._draw_job = None
        self._draw()

    def _draw(self):
        if getattr(self, "_closing", False) or not (_alive(self) and _alive(self.cv)):
            return
        try:
            w, h = self.winfo_width(), self.winfo_height()
            if w < 8 or h < 8:
                return
            self.cv.delete("shape")
            p, cw, ch = self._pad, self._cw, self._ch
            x1, y1, x2, y2 = p, p, p + cw, p + ch
            if self._pad:
                # 有留白时才画投影（留白区域内才看得见）
                for dy, grow, col in ((6, 2, "#E9ECF3"), (3, 1, "#F3F4F9")):
                    round_rect(self.cv, x1 - grow + 3, y1 + dy, x2 + grow - 3, y2 + dy - 3,
                               18 + grow, fill=col, outline="", tags=("shape",))
                round_rect(self.cv, x1, y1, x2 - 1, y2 - 1, 18, fill=CARD, outline=CARD,
                           tags=("shape",))
            else:
                self.cv.create_rectangle(x1, y1, max(x1 + 1, x2 - 1), max(y1 + 1, y2 - 1),
                                         fill=CARD, outline=LINE, tags=("shape",))
            self.cv.tag_lower("shape")
            if self._win is not None and _alive(self.body):
                self.cv.coords(self._win, x1 + 1, y1 + 1)
                self.cv.itemconfigure(self._win, width=max(1, cw - 2), height=max(1, ch - 2))
        except (tk.TclError, RuntimeError):
            return

    def show(self):
        if getattr(self, "_closing", False):
            return
        try:
            root = self._parent.winfo_toplevel()
            x = root.winfo_rootx() + max(0, (root.winfo_width() - self._mw) // 2)
            y = root.winfo_rooty() + max(0, (root.winfo_height() - self._mh) // 2)
        except Exception:
            x = y = 100
        if self.mask is not None and _alive(getattr(self.mask, "top", None)):
            try:
                self.mask._place(self._parent)
                self.mask.top.deiconify()
            except Exception:
                pass
        self.geometry(f"{self._mw}x{self._mh}+{x}+{y}")
        self.deiconify()
        try:
            self.update_idletasks()
        except Exception:
            pass
        self._draw()
        self.lift()
        try:
            self.grab_set()
        except Exception:
            pass
        prev_job = getattr(self, "_draw_job", None)
        self._draw_job = None
        if prev_job is not None:
            try:
                self.after_cancel(prev_job)
            except Exception:
                pass
        try:
            self._draw_job = self.after(40, self._draw_scheduled)
        except Exception:
            self._draw_job = None

    @staticmethod
    def _detach_descendants(widget) -> None:
        stack = [widget]
        visited: set[int] = set()
        while stack:
            cur = stack.pop()
            if cur is None or id(cur) in visited:
                continue
            visited.add(id(cur))
            children = getattr(cur, "children", None)
            if isinstance(children, dict):
                stack.extend(list(children.values()))
            if cur is widget:
                continue
            for attr in ("_cmd", "_copy_handler"):
                if hasattr(cur, attr):
                    try:
                        setattr(cur, attr, None)
                    except Exception:
                        pass
            menu = getattr(cur, "_menu", None)
            if menu is not None:
                try:
                    cur._menu = None
                except Exception:
                    pass
                if getattr(menu, "master", None) is cur:
                    try:
                        menu.destroy()
                    except Exception:
                        pass

    def close(self):
        if getattr(self, "_closing", False):
            return
        self._closing = True
        job = getattr(self, "_draw_job", None)
        self._draw_job = None
        if job is not None:
            try:
                self.after_cancel(job)
            except Exception:
                pass
        try:
            self.grab_release()
        except Exception:
            pass
        try:
            self.withdraw()
        except Exception:
            pass
        try:
            self._detach_descendants(self)
        except Exception:
            pass
        mask = getattr(self, "mask", None)
        self.mask = None
        if mask is not None:
            try:
                mask.destroy()
            except Exception:
                pass
        try:
            self.destroy()
        except Exception:
            pass
        self.cv = None
        self.body = None
        self._parent = None
        self._drag = None
        self._win = None


def section_title(master, text: str, sub: str | None = None, bg: str = CARD) -> tk.Frame:
    wrap = tk.Frame(master, bg=bg)
    tk.Label(wrap, text=text, bg=bg, fg=TEXT, font=f(13.5, "bold")).pack(anchor="w")
    if sub:
        tk.Label(wrap, text=sub, bg=bg, fg=T4, font=f(11.5)).pack(anchor="w", pady=(2, 0))
    return wrap


class Badge(tk.Label):
    """旧接口：文字小徽标。"""

    PAL = {"muted": ("#F0F0F5", T2), "ok": (GREEN_SOFT, "#12795A"),
            "warn": (ORANGE_SOFT, ORANGE), "err": (RED_SOFT, RED),
            "info": (PRIMARY_SOFT, PRIMARY)}

    def __init__(self, master, text: str = "", kind: str = "muted", **kw):
        bg, fg = self.PAL[kind]
        super().__init__(master, text=text, bg=bg, fg=fg, font=f(10.5), padx=8, pady=2, **kw)
        self._kind = kind

    def set(self, text: str, kind=None):
        if kind:
            self._kind = kind
        if not _alive(self):
            return
        bg, fg = self.PAL[self._kind]
        try:
            self.configure(text=text, bg=bg, fg=fg)
        except tk.TclError:
            pass

def hairline(master, color: str = LINE2, **kw) -> tk.Frame:
    return tk.Frame(master, bg=color, height=1, **kw)


def panel_head(master, kicker: str, title: str, desc: str = "") -> tuple:
    """步骤卡片顶部一行：第 N 步 + 标题 + 灰色说明 + 右侧操作区。

    返回 (整行 Frame, 右侧操作区 Frame)。高度按 CSS 13px 上下内边距 + 34px 按钮算。
    """
    box = tk.Frame(master, bg=CARD)
    row = tk.Frame(box, bg=CARD)
    row.pack(fill="x", padx=16, pady=(12, 11))
    pk = tk.Canvas(row, bg=CARD, highlightthickness=0, bd=0, height=18)
    fnt = f(11, "bold")
    pk.configure(width=text_w(kicker, fnt) + 16)
    pk.pack(side="left", padx=(0, 14))

    def _draw(_e=None):
        if not _alive(pk):
            return
        try:
            pk.delete("all")
            w, h = pk.winfo_width(), pk.winfo_height()
            if w < 4:
                return
            round_rect(pk, 0, 0, w, h, 9, fill=PRIMARY_SOFT, outline="")
            pk.create_text(w / 2, h / 2, text=kicker, fill=PRIMARY, font=fnt)
        except tk.TclError:
            return

    pk.bind("<Configure>", _draw)
    tk.Label(row, text=title, bg=CARD, fg=TEXT, font=f(15, "bold")).pack(side="left")
    if desc:
        tk.Label(row, text=desc, bg=CARD, fg=T4, font=f(11.5), anchor="w"
                 ).pack(side="left", padx=(14, 0))
    act = tk.Frame(row, bg=CARD)
    act.pack(side="right")
    hairline(box, LINE2).pack(fill="x")
    box.pack(fill="x")
    return box, act
