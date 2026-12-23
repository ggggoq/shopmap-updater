# -*- coding: utf-8 -*-
"""第 3 步 · 导入素材；第 4 步 · 定日期和条数（含排期预览弹窗）。"""
from __future__ import annotations

import json
import os
import queue
from datetime import timedelta
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tkinter import filedialog, ttk
from .lifecycle import checkpoint

from . import activity
from . import diag
from . import map_client as pmc
from . import material_importer as mi
from . import runlog
from . import theme as T
from . import thumbs
from . import ui_mode as ui
from .publish import batch as pb
from . import ailabel
from . import batchlog
from .publish import platpref
from .publish import schedule as ps
from .settings import work_dir

STATE = work_dir() / "importer_state.json"
DEFAULT_FOLDER = r"\\192.168.2.19\团队文件-历史图片空间\8-抖音剪辑视频\直播切片\11.27剪辑"


def _load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(st: dict) -> None:
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _mb(n: int) -> str:
    try:
        return f"{n / 1048576:.1f} MB"
    except Exception:
        return "-"


def _short_reason_text(note: str, default: str, max_chars: int = 10) -> str:
    s = (note or "").strip()
    if s.startswith(pmc.FIX_HINT):
        s = s[len(pmc.FIX_HINT):].strip()
    s = " ".join(s.split())
    if not s:
        return default
    if len(s) > max_chars:
        return s[:max_chars - 1] + "…"
    return s


def _scan_status_badge(it) -> tuple[str, str]:
    """返回第 3 步状态胶囊的 (可读短标签, 样式级别: 'ok' | 'warn' | 'err')。"""
    hit = bool(getattr(it, "hit", False))
    note = (getattr(it, "note", "") or "").strip()
    kh = (getattr(it, "kuanhao", "") or "").strip()
    if hit:
        if not note:
            return "就绪", "ok"
        miss_tb = "光合商品ID" in note
        miss_dy = "抖音商品ID" in note
        if miss_tb and miss_dy:
            return "缺双平台ID", "warn"
        if miss_tb:
            return "缺光合ID", "warn"
        if miss_dy:
            return "缺抖音ID", "warn"
        return _short_reason_text(note, "缺平台ID"), "warn"
    if not kh or "没有款号" in note or "款号为空" in note:
        return "缺款号", "err"
    if "不在商品对应表" in note or "不在对照表" in note:
        return "不在对照表", "err"
    if "有歧义" in note or "条记录" in note or "冲突" in note:
        return "对照表冲突", "err"
    return _short_reason_text(note, "缺商品主数据"), "err"


def _summarize_scan_issues(items: list[mi.VideoItem], max_per_group: int = 15) -> list[str]:
    """把扫描未命中与有提示的视频按原因/款号聚合为精简日志行，避免大批量刷屏。"""
    miss_groups: dict[str, list[mi.VideoItem]] = {}
    warn_groups: dict[str, list[mi.VideoItem]] = {}
    for it in items:
        note = (getattr(it, "note", "") or "").strip()
        if it.hit and not note:
            continue
        label, kind = _scan_status_badge(it)
        bucket = warn_groups if kind == "warn" else miss_groups
        bucket.setdefault(label, []).append(it)

    lines: list[str] = []

    def _emit(prefix: str, groups: dict[str, list[mi.VideoItem]]) -> None:
        for label, group in groups.items():
            if label == "缺款号" or all(not (x.kuanhao or "").strip() for x in group):
                names = [x.name for x in group]
                limit = min(max_per_group, 8)
                shown = "、".join(names[:limit])
                if len(names) > limit:
                    shown += f" 等共 {len(names)} 个"
                lines.append(f"{prefix} - {label}（{len(group)} 个视频）：{shown}")
                continue
            by_kh: dict[str, int] = {}
            for x in group:
                key = (x.kuanhao or "").strip() or x.name
                by_kh[key] = by_kh.get(key, 0) + 1
            parts = [f"{kh}({cnt})" if cnt > 1 else kh for kh, cnt in by_kh.items()]
            shown = "、".join(parts[:max_per_group])
            if len(parts) > max_per_group:
                shown += f" 等共 {len(parts)} 个款号"
            lines.append(
                f"{prefix} - {label}（{len(by_kh)} 个款号 / {len(group)} 个视频）：{shown}"
            )

    _emit("扫描未命中明细", miss_groups)
    _emit("扫描提示明细", warn_groups)
    return lines


class _HoverTip:
    """轻量原生 Tk 悬停提示（同一列表复用单个浮窗；headless 安全且防 TclError）。"""

    def __init__(self, anchor_widget) -> None:
        self._anchor = anchor_widget
        self._win: tk.Toplevel | None = None
        self._job: str | None = None
        self._owner = None
        self._text: str = ""
        self._pos: tuple[int, int] = (0, 0)

    def schedule(self, owner, text: str, x_root: int, y_root: int, delay_ms: int = 220) -> None:
        msg = (text or "").strip()
        if not msg or ui.is_headless():
            self.hide()
            return
        # 已经在当前行显示相同内容时不再重复抖动重建
        if self._win is not None and self._owner is owner and self._text == msg:
            return
        self._cancel_job()
        if self._owner is not owner:
            self._destroy_win()
        self._owner = owner
        self._text = msg
        self._pos = (int(x_root), int(y_root))
        try:
            self._job = owner.after(delay_ms, self._show)
        except tk.TclError:
            self._job = None

    def show_now(self, owner, text: str, x_root: int, y_root: int) -> None:
        msg = (text or "").strip()
        if not msg or ui.is_headless():
            self.hide()
            return
        self._cancel_job()
        self._owner = owner
        self._text = msg
        self._pos = (int(x_root), int(y_root))
        self._show()

    def _cancel_job(self) -> None:
        job = self._job
        self._job = None
        if not job:
            return
        for target in (self._owner, self._anchor):
            if target is None:
                continue
            try:
                target.after_cancel(job)
                return
            except tk.TclError:
                continue

    def _destroy_win(self) -> None:
        win = self._win
        self._win = None
        if win is None:
            return
        try:
            if win.winfo_exists():
                win.destroy()
        except tk.TclError:
            pass

    def _show(self) -> None:
        self._job = None
        if ui.is_headless() or not self._text or self._owner is None:
            return
        try:
            if not self._owner.winfo_exists():
                self.hide()
                return
            self._destroy_win()
            win = tk.Toplevel(self._owner)
            win.withdraw()
            win.overrideredirect(True)
            try:
                win.wm_attributes("-topmost", True)
            except tk.TclError:
                pass
            box = tk.Frame(win, bg="#1F2430", highlightthickness=1,
                           highlightbackground="#343B4D", bd=0)
            box.pack(fill="both", expand=True)
            tk.Label(
                box, text=self._text, bg="#1F2430", fg="#FFFFFF",
                justify="left", wraplength=380, padx=10, pady=7,
                font=T.f(11.5),
            ).pack()
            win.update_idletasks()
            tw = win.winfo_reqwidth()
            th = win.winfo_reqheight()
            sw = win.winfo_screenwidth()
            sh = win.winfo_screenheight()
            x = self._pos[0] + 14
            y = self._pos[1] + 18
            if x + tw > sw - 12:
                x = max(12, self._pos[0] - tw - 12)
            if y + th > sh - 12:
                y = max(12, self._pos[1] - th - 12)
            win.wm_geometry(f"+{x}+{y}")
            win.deiconify()
            self._win = win
        except tk.TclError:
            self._destroy_win()

    def hide(self, owner=None) -> None:
        if owner is not None and self._owner is not None and self._owner is not owner:
            return
        self._cancel_job()
        self._destroy_win()
        self._owner = None
        self._text = ""


class TreeShim:
    """最小 Treeview 兼容层：只提供 --gui-run 用到的那几个方法。"""

    def __init__(self) -> None:
        self.order: list[str] = []
        self.vals: dict[str, tuple] = {}

    def clear(self) -> None:
        self.order = []
        self.vals = {}

    def add(self, iid: str, values: tuple) -> str:
        if iid not in self.vals:
            self.order.append(iid)
        self.vals[iid] = tuple(values)
        return iid

    def delete(self, *iids) -> None:
        for iid in iids:
            if iid in self.vals:
                self.order.remove(iid)
                self.vals.pop(iid, None)

    def insert(self, parent="", index="end", iid=None, values=()) -> str:
        iid = iid or f"I{len(self.order) + 1:03d}"
        return self.add(iid, values)

    def get_children(self, *a) -> tuple:
        return tuple(self.order)

    def item(self, iid, key=None, **kw):
        if key == "values":
            return self.vals.get(iid, ())
        return {"values": self.vals.get(iid, ())}

    def see(self, *a) -> None:
        pass

    def yview(self, *a) -> None:
        pass


class ImportStep:
    """第 3 步卡片。"""

    COLS = [("选", 52), ("视频文件", 0), ("款号", 112), ("光合商品ID", 150),
            ("抖音商品ID", 150), ("状态", 176)]
    ROW_H = 50

    def __init__(self, app) -> None:
        self.app = app
        self.items: list[mi.VideoItem] = []
        self.checked: dict[str, bool] = {}
        self.tree = TreeShim()
        self.q: "queue.Queue[tuple]" = queue.Queue()
        self.running = False
        self._scanning = False
        self._row_widgets: dict[str, tk.Canvas] = {}

        st = _load_state()
        self.folder_var = tk.StringVar(value=st.get("folder") or DEFAULT_FOLDER)
        self.day_count = tk.IntVar(value=1)
        self.day = 0
        self.day_paths = [self.folder_var.get()]
        self.scans = {}
        self.cleaned_folders = {}  # 文件夹 → 清理后剩余的路径，仅用于本批排期允许少排
        self.scan_folder = None
        self.img_var = tk.BooleanVar(value=True)
        self.ai_var = tk.BooleanVar(value=True)

        self.card = T.Card(app.stage, pad=0, shadow=False)
        head, act = T.panel_head(
            self.card.body, "第 3 步", "导入素材",
            "选文件夹 → 扫描 → 勾选；写入表格时自动建行、补主图、AI 写文案")
        self.btn_next = T.Btn(act, "下一步：定日期 →", self._next, kind="primary")
        self.btn_next.pack(side="left")

        body = tk.Frame(self.card.body, bg=T.CARD)
        body.pack(fill="both", expand=True)

        sec = tk.Frame(body, bg=T.CARD)
        sec.pack(fill="x", padx=16, pady=(7, 10))
        days = tk.Frame(sec, bg=T.CARD)
        days.pack(fill="x", pady=(0, 6))
        tk.Label(days, text="要发布多少天的任务", bg=T.CARD, font=T.f(12, "bold")).pack(side="left")
        count = ttk.Combobox(days, state="readonly", width=4, textvariable=self.day_count,
                             values=list(range(1, 32)))
        count.pack(side="left", padx=8)
        count.bind("<<ComboboxSelected>>", lambda _: self._resize_days())
        tk.Label(days, text="天　·　每天选一个独立文件夹，点日期切换勾选素材", bg=T.CARD,
                 fg=T.T3, font=T.f(11.5)).pack(side="left")
        self.day_list = ttk.Treeview(sec, columns=("day", "folder", "count"),
                                     show="headings", height=1, selectmode="browse")
        for key, label, width in (("day", "任务日", 82), ("folder", "素材文件夹", 400),
                                  ("count", "扫描 / 已选", 110)):
            self.day_list.heading(key, text=label)
            self.day_list.column(key, width=width, stretch=key == "folder")
        self.day_list.pack(fill="x", pady=(0, 5))
        self.day_list.bind("<<TreeviewSelect>>", self._select_day)
        self.day_list.bind("<Double-1>", lambda _: self._pick())
        path = tk.Frame(sec, bg=T.CARD)
        path.pack(fill="x")
        self.entry = tk.Entry(path, textvariable=self.folder_var, relief="flat",
                              bg="#FCFCFE", fg=T.T2, font=T.f(12.5),
                              highlightthickness=1, highlightbackground=T.LINE,
                              highlightcolor=T.PRIMARY_LINE, insertbackground=T.TEXT)
        self.entry.pack(side="left", fill="x", expand=True, ipady=4)
        T.Btn(path, "选择…", self._pick).pack(side="left", padx=(8, 0))
        self.btn_scan = T.Btn(path, "扫描文件夹", self._scan, kind="accent")
        self.btn_scan.pack(side="left", padx=(8, 0))

        # 工具行
        bar = tk.Frame(body, bg=T.CARD, height=44)
        bar.pack(fill="x", padx=16)
        bar.pack_propagate(False)
        T.Btn(bar, "全选", lambda: self._set_all(True), size="sm").pack(side="left")
        T.Btn(bar, "全不选", lambda: self._set_all(False), size="sm"
              ).pack(side="left", padx=(8, 0))
        T.Btn(bar, "刷新抖店目录", self._refresh_catalog, size="sm"
              ).pack(side="left", padx=(8, 0))
        tk.Frame(bar, bg=T.CARD, width=10).pack(side="left")
        self.chk_img = T.Check(bar, "上传主图", value=True, command=self.img_var.set)
        self.chk_img.pack(side="left")
        self.chk_ai = T.Check(bar, "跑 AI 生成标题/正文/话题", value=True,
                              command=self.ai_var.set)
        self.chk_ai.pack(side="left", padx=(16, 0))
        self.img_var.trace_add("write", lambda *_: self.chk_img.set(bool(self.img_var.get())))
        self.ai_var.trace_add("write", lambda *_: self.chk_ai.set(bool(self.ai_var.get())))
        self.hint = T.Chip(bar, "还没有扫描", kind="plain")
        self.hint.pack(side="right")

        # 表头 + 行
        self.head = T.ListHead(body, [(t, w) for t, w in self.COLS], h=32)
        self.head.pack(fill="x", padx=(14, 23), pady=(10, 0))
        self.rows = T.VScroll(body, bg=T.CARD)
        self.rows.pack(fill="both", expand=True, padx=14, pady=(6, 14))
        self._hover_tip = _HoverTip(self.card)
        for w, seq in (
            (self.rows.canvas, "<MouseWheel>"),
            (self.rows.canvas, "<Configure>"),
            (self.rows._track, "<Button-1>"),
            (self.rows._track, "<B1-Motion>"),
        ):
            w.bind(seq, lambda _e: self._hover_tip.hide(), add="+")
        self.empty = tk.Label(self.rows.inner, text="还没有扫描", bg=T.CARD, fg=T.T4,
                              font=T.f(12.5))
        self.empty.pack(pady=40)

        # --gui-run 要读 .log；第 3 步界面不放日志框（Demo 没有），但保留控件
        self.log = T.LogBox(self.card.body, h=40)
        self.folder_var.trace_add("write", self._path_changed)
        self._resize_days()
        self._refresh_hint()
        self._poll()

    # ---------- 提示 / 行 ----------
    def _refresh_hint(self) -> None:
        n = sum(1 for k, v in self.checked.items() if v)
        if not self.items:
            self.hint.set("没有待发布视频" if self.scan_folder else "还没有扫描", "plain")
        else:
            self.hint.set(f"{len(self.items)} 个视频 · 已勾选 {n}", "plain")
        if self.day_list.exists(str(self.day)):
            text = f"{len(self.items)} / {n}" if self.scan_folder else "待扫描"
            self.day_list.item(str(self.day), values=(f"第 {self.day+1} 天",
                               self.folder_var.get() or "请选择文件夹", text))

    def _path_changed(self, *_):
        path = self.folder_var.get().strip()
        self.day_paths[self.day] = path
        if self.scan_folder and Path(path) != Path(self.scan_folder):
            self.items, self.checked, self.scan_folder = [], {}, None
            self.tree.clear()
            self.scans.pop(self.day, None)
            self._render_rows()
        self._refresh_hint()

    def _resize_days(self):
        n = self.day_count.get()
        if self._scanning:
            self.day_count.set(len(self.day_list.get_children()))
            return
        while len(self.day_paths) < n:
            self.day_paths.append("")
        if self.day >= n:
            self._switch_day(n - 1)
        for iid in self.day_list.get_children()[n:]:
            self.day_list.delete(iid)
        for i in range(n):
            if not self.day_list.exists(str(i)):
                self.day_list.insert("", "end", iid=str(i), values=(
                    f"第 {i+1} 天", self.day_paths[i] or "请选择文件夹", "待扫描"))
        self.day_list.configure(height=min(n, 5))
        self.day_list.selection_set(str(self.day))
        self._refresh_hint()

    def _select_day(self, _event):
        ids = self.day_list.selection()
        if not ids or int(ids[0]) == self.day:
            return
        if self._scanning:
            self.day_list.selection_set(str(self.day))
            return
        self._switch_day(int(ids[0]))

    def _switch_day(self, index):
        if self.scan_folder:
            self.scans[self.day] = (self.items, self.checked, self.tree)
        self.day = index
        self.scan_folder = None
        self.folder_var.set(self.day_paths[index])
        self.items, self.checked, self.tree = self.scans.get(index, ([], {}, TreeShim()))
        self.scan_folder = self.day_paths[index] if index in self.scans else None
        self._render_rows()

    def sources(self):
        """None 表示尚未扫描；空集合表示用户明确全不选。"""
        result = []
        for i, folder in enumerate(self.day_paths[:self.day_count.get()]):
            scan = self.scans.get(i)
            if i == self.day:
                scan = (self.items, self.checked, self.tree) if self.scan_folder else None
            chosen = None if scan is None else frozenset(
                it.abs_path for it in scan[0] if scan[1].get(it._iid))
            result.append((folder, chosen))
        return tuple(result)

    def _clear_rows(self) -> None:
        tip = getattr(self, "_hover_tip", None)
        if tip is not None:
            tip.hide()
        for w in self.rows.inner.winfo_children():
            w.destroy()
        self._row_widgets = {}

    def _render_rows(self) -> None:
        self._clear_rows()
        if not self.items:
            tk.Label(self.rows.inner, text="没有待发布视频" if self.scan_folder else "还没有扫描", bg=T.CARD, fg=T.T4,
                     font=T.f(13, "bold")).pack(pady=(44, 6))
            tk.Label(self.rows.inner, text="选好素材文件夹后点【扫描文件夹】，程序会按款号匹配商品",
                     bg=T.CARD, fg=T.T4, font=T.f(12.5)).pack()
        for it in self.items:
            iid = getattr(it, "_iid", None)
            row = _ScanRow(self.rows.inner, self, it, iid)
            row.pack(fill="x")
            self._row_widgets[iid] = row
        self.rows.reset()
        self._refresh_hint()

    def _next(self) -> None:
        if self.running:
            return
        seen = set()
        for i, (folder, selected) in enumerate(self.sources(), 1):
            only_published = self.cleaned_folders.get(Path(folder)) == frozenset()
            if not folder or Path(folder) in seen or (selected == frozenset() and not only_published):
                self.app.toast(f"第 {i} 天：请选择独立文件夹，并至少保留一条素材")
                return
            seen.add(Path(folder))
        self.app.after_step(3, 4)

    def on_show(self) -> None:
        self._refresh_hint()

    # ---------- 动作 ----------
    def _pick(self) -> None:
        p = filedialog.askdirectory(title="选择素材文件夹", initialdir=self.folder_var.get())
        if p:
            self.folder_var.set(p)
            if self.day == 0:
                _save_state({**_load_state(), "folder": p})

    def _toggle(self, iid: str) -> None:
        self.checked[iid] = not self.checked.get(iid, False)
        w = self._row_widgets.get(iid)
        if w is not None:
            w.redraw()
        self._refresh_hint()

    def _set_all(self, v: bool) -> None:
        for iid in self.tree.get_children():
            self.checked[iid] = bool(v)
        for w in self._row_widgets.values():
            w.redraw()
        self._refresh_hint()

    def _scan_unpublished(self, folder, index):
        items = mi.scan_folder(Path(folder).absolute())
        keep, skipped, retained = pb.skip_published(items, index, delete=not ui.is_headless())
        self.q.put(("cleanup", (folder, frozenset(it.abs_path for it in keep), skipped, retained)))
        return keep

    def _show_cleanup(self, folder, remaining, skipped, retained):
        path = Path(folder)
        if not skipped:
            if not remaining.issubset(self.cleaned_folders.get(path, ())):
                self.cleaned_folders.pop(path, None)
            return
        self.cleaned_folders[path] = remaining
        msg = f"{folder}\n已跳过 {len(skipped)} 个已发布视频，已清理 {len(skipped) - len(retained)} 个。"
        if retained:
            msg += "\n未删除：" + "、".join(retained[:6])
            if len(retained) > 6:
                msg += f" 等 {len(retained)} 个"
        ui.info(self, "已发布视频提醒", msg)

    def _scan(self) -> None:
        folder = self.folder_var.get().strip()
        if not folder or not Path(folder).is_dir():
            ui.warn(self, "文件夹不可达", folder)
            return
        if self._scanning:
            return
        self._scanning = True
        self._scanning_path = folder
        self.running = True          # --gui-run 的 pump 靠这个判断扫描结束
        self.btn_scan.set_text("扫描中…")
        self.btn_scan.state(["disabled"])
        self.app.status(f"扫描 {Path(folder).name} …")
        self.log.line(f"扫描文件夹：{folder}")
        runlog.record("素材导入", f"扫描文件夹：{folder}")

        def work():
            try:
                items = self._scan_unpublished(folder, pb.existing_index(published_only=True))
                self.q.put(("log", f"扫到 {len(items)} 个视频，正在查「商品对应表」…"))
                goods = mi.resolve_goods(
                    items,
                    progress=lambda i, n, kh: self.q.put(("scan_prog", (i, n, kh))),
                    refresh=True,
                )
                mi.annotate(items, goods)
                self.q.put(("scanned", (items, None)))
            except Exception as exc:  # noqa: BLE001
                self.q.put(("scanned", (None, exc)))

        self.app.workers.start(work, name="扫描素材")

    def _apply_scan(self, payload) -> None:
        items, err = payload
        self._scanning = False
        self.running = False
        self.btn_scan.set_text("扫描文件夹")
        self.btn_scan.state(["!disabled"])
        if err is not None:
            err_msg = f"扫描失败：{type(err).__name__}: {err}"
            self.log.line(err_msg)
            runlog.record("素材导入", err_msg, level="ERROR")
            for line in diag.log_lines(err):
                runlog.record("素材导入", line, level="ERROR")
            self.app.status_done("扫描失败")
            ui.error(self, "扫描失败", diag.body(err, "扫描失败"))
            return
        if Path(self.folder_var.get()) != Path(self._scanning_path):
            runlog.record("素材导入", "扫描结果已忽略：文件夹已更换，请重新扫描")
            self.app.status_done("文件夹已更换，请重新扫描")
            return
        self.scan_folder = self._scanning_path
        self.items = items
        self.checked = {}
        self.tree.clear()
        for i, it in enumerate(items):
            iid = f"v{i}"
            it._iid = iid  # type: ignore[attr-defined]
            e = it.goods
            st_txt = "就绪" if it.hit else (it.note or "缺商品主数据")
            self.tree.add(iid, ("[x]" if it.hit else "[ ]", it.name, it.kuanhao or "-",
                                e.get("光合商品ID") or "-", e.get("抖音商品ID") or "-",
                                st_txt))
            self.checked[iid] = bool(it.hit)
        self._render_rows()
        hit = sum(1 for i in items if i.hit)
        partial = sum(1 for i in items if i.hit and (i.note or "").strip())
        miss = len(items) - hit
        kh_count = len({i.kuanhao for i in items if i.kuanhao})
        ready_desc = f"{hit} 个就绪（{partial} 个缺单平台ID）" if partial else f"{hit} 个就绪"
        summary = f"扫描到 {len(items)} 个视频，{kh_count} 个款号；其中 {ready_desc}，{miss} 个缺商品主数据"
        self.log.line(summary)
        runlog.record("素材导入", summary)
        for line in _summarize_scan_issues(items):
            self.log.line(line)
            runlog.record("素材导入", line, level="WARN")
        self.app.status_done(f"扫描完成：{len(items)} 个视频")

    def _refresh_catalog(self) -> None:
        if self.running:
            return
        self.running = True
        self.btn_next.state(["disabled"])
        self.app.status("正在刷新抖店商品目录…")
        self.app.workers.start(self._catalog_worker, name="刷新商品目录")

    def _catalog_worker(self) -> None:
        try:
            n = mi.refresh_catalog(progress=lambda t: self.q.put(("progress", (0, t))),
                                   log=lambda m: self.q.put(("log", m)))
            self.q.put(("log", f"抖店目录刷新完成，共 {n} 条"))
        except Exception as exc:  # noqa: BLE001
            self.q.put(("error", exc))
        finally:
            self.q.put(("done", None))

    # --gui-run 入口：勾了的直接导入（Demo 第 3 步只有「下一步」，这里保留动作）
    def _start(self) -> None:
        if self.running:
            return
        picked = [it for it in self.items
                  if self.checked.get(getattr(it, "_iid", ""))]
        if not picked:
            ui.warn(self, "没选", "请至少勾选一个视频")
            return
        self.running = True
        self.btn_next.state(["disabled"])
        with_image = bool(self.img_var.get())
        with_ai = bool(self.ai_var.get())
        self.app.workers.start(self._worker, (picked, with_image, with_ai), name="导入素材")

    def _worker(self, items, with_image: bool, with_ai: bool) -> None:
        try:
            runlog.start_batch("素材批量导入", {"视频数": len(items), "补主图": with_image, "提交AI": with_ai})
            self.q.put(("log", f"开始导入 {len(items)} 行…"))
            res = mi.import_items(items, dry_run=False)
            self.q.put(("log", f"新建 {res['created']} 行，更新 {len(res['updates'])} 行"))
            need = {rid: it.kuanhao for rid, it in res["updates"]}
            videos = {rid: it.abs_path for rid, it in res["updates"]}
            for rid, it in zip(res.get("new_aligned", []), res["plan"]):
                if rid:
                    need[rid] = it.kuanhao
                    videos[rid] = it.abs_path
            ids = list(dict.fromkeys(list(res["new_ids"]) + [rid for rid, _ in res["updates"]]))
            self._media(need, ids, with_image, with_ai, videos=videos)
            self.q.put(("done", None))
        except Exception as exc:  # noqa: BLE001
            self.q.put(("log", f"❌ {type(exc).__name__}: {exc}"))
            self.q.put(("error", exc))

    def _media(self, need: dict, ids: list, with_image: bool, with_ai: bool,
               *, videos: dict[str, str] | None = None) -> dict:
        """补商品主图（缺抖店主图时自动从视频抽帧兜底）+ 提交表格 AI 任务，返回结果汇总。"""
        checkpoint()
        videos = videos or {}
        summary = {
            "pic_total": len(need) if with_image else 0,
            "pic_ok": 0,
            "pic_from_video": 0,
            "pic_failed": 0,
            "pic_no_source": 0,
            "ai_batches": 0,
            "ai_submitted": 0,
            "ai_failed": 0,
            "ai_skipped_no_pic": 0,
        }
        uploaded_ok: set[str] = set()
        if with_image and need:
            shim_ok, shim_msg = mi.shim_status()
            if not shim_ok:
                summary["pic_failed"] = len(need)
                self.q.put(("log", f"⚠ 跳过主图上传：{shim_msg}"))
            else:
                self.q.put(("progress", (4, "正在准备商品主图（缺主图时自动从视频提取）…")))
                pics = mi.catalog_pics(
                    log=lambda m: self.q.put(("log", "  " + str(m))),
                    progress=lambda p, msg: self.q.put(("progress", (min(p, 4), msg)))) or {}
                if not pics:
                    self.q.put(("log", "⚠ 未获取到抖店商品目录，将改用本地缓存或从视频提取图片…"))
                ok = 0
                from_video = 0
                failed = 0
                no_pic = 0

                def _resolve_task(kh: str, video_path: str):
                    if self.app.workers.stop.is_set():
                        return None, ""
                    return mi.resolve_pic(
                        kh,
                        catalog_url=pics.get((kh or "").strip().upper(), ""),
                        video_path=video_path,
                    )

                # 同款号有本地/抖店主图时只拉一次；缺主图需抽帧时按 (款号, 视频路径) 各自提取。
                key_for: dict[str, tuple[str, str]] = {}
                for rid, kh in need.items():
                    ukh = (kh or "").strip().upper()
                    vpath = videos.get(rid, "")
                    if ukh and (pics.get(ukh) or mi._cached_local_pic(ukh)):
                        key_for[rid] = (ukh, vpath)
                        # 同款号共享同一个任务键，若下载失败仍可回退该视频抽帧
                    else:
                        key_for[rid] = (ukh, vpath)

                with ThreadPoolExecutor(max_workers=4) as pool:
                    futures: dict[tuple[str, str], object] = {}
                    for rid in need:
                        k = key_for[rid]
                        if k not in futures:
                            futures[k] = pool.submit(_resolve_task, k[0], k[1])
                    for i, (rid, kh) in enumerate(need.items(), 1):
                        checkpoint()
                        p, source = futures[key_for[rid]].result()
                        checkpoint()
                        if p is None:
                            no_pic += 1
                            if no_pic <= 8:
                                vtip = f"（视频：{Path(videos[rid]).name}）" if videos.get(rid) else ""
                                self.q.put(("log", f"  ! 款号 {kh or '-'} 无法获取主图且视频提取图片失败{vtip}，已跳过上传"))
                        elif mi.attach_pic(rid, p):
                            ok += 1
                            uploaded_ok.add(rid)
                            if source == "视频截帧":
                                from_video += 1
                        else:
                            failed += 1
                            self.q.put(("log", f"  ! 主图上传未确认 recordId={rid} 款号={kh or '-'} 来源={source}"))
                        self.q.put(("progress", (5 + int(85 * i / len(need)),
                                                f"上传主图 {i}/{len(need)}")))
                summary["pic_ok"] = ok
                summary["pic_from_video"] = from_video
                summary["pic_failed"] = failed
                summary["pic_no_source"] = no_pic
                self.q.put(("log", f"主图已确认上传 {ok}/{len(need)} 行"
                                   + (f"（其中视频提取 {from_video} 行）" if from_video else "")
                                   + (f"（{failed} 行未确认，请核对钉钉主表）" if failed else "")
                                   + (f"（{no_pic} 行无法获取或提取图片）" if no_pic else "")))
        checkpoint()
        if with_ai and ids:
            # 门禁：原本需要补主图却没确认上传成功的行，绝不提交给钉钉 AI，
            # 防止图片列为空导致标题/正文/话题全部生成「请你提供有效的图片」。
            dedup_ids = list(dict.fromkeys(ids))
            if with_image and need:
                ai_ids = [rid for rid in dedup_ids if (rid not in need) or (rid in uploaded_ok)]
                skipped_ai = len(dedup_ids) - len(ai_ids)
            else:
                ai_ids = dedup_ids
                skipped_ai = 0
            summary["ai_skipped_no_pic"] = skipped_ai
            if skipped_ai:
                self.q.put(("log", f"⚠ 有 {skipped_ai} 行主图未确认上传，已跳过提交 AI 文案任务"
                                   "（避免钉钉返回「请提供有效图片」）；请导出当前日志排查后重试。"))
            if ai_ids:
                shim_ok, shim_msg = mi.shim_status()
                if not shim_ok:
                    summary["ai_batches"] = (len(ai_ids) + 9) // 10
                    summary["ai_failed"] = summary["ai_batches"]
                    self.q.put(("log", f"⚠ 跳过 AI 任务提交：{shim_msg}"))
                else:
                    self.q.put(("progress", (90, f"正在提交 {len(ai_ids)} 行 AI 文案任务…")))
                    self.q.put(("log", f"提交 AI 文案任务（{len(ai_ids)} 行，每批 10 行；受理后钉钉后台异步生成）…"))
                    for start in range(0, len(ai_ids), 10):
                        checkpoint()
                        end = min(start + 10, len(ai_ids))
                        summary["ai_batches"] += 1
                        self.q.put(("progress", (90 + int(8 * start / max(1, len(ai_ids))),
                                                 f"提交 AI 文案任务 {start + 1}–{end}/{len(ai_ids)}…")))
                        ok = mi.run_ai(ai_ids[start:end])
                        if ok:
                            summary["ai_submitted"] += 1
                        else:
                            summary["ai_failed"] += 1
                        self.q.put(("log", f"  第 {start + 1}–{end} 行："
                                    + ("已受理（后台异步生成中，请下一步检查实际文案）"
                                       if ok else "未确认受理，请先核对钉钉主表再决定是否手动点「生成」")))
        return summary

    # ---------- 写入表格（预览窗 → 建行 + 主图 + AI + 定时 + 平台 + 关键词） ----------
    def _write_plan(self, plan: list[dict], prefs: dict, kw_pairs: list,
                    *, ai_pairs: list, scanned_items: list) -> None:
        """预览窗【写入表格】= 一步到底。

        计划里还是 "pending:<视频路径>" 的行先导入、换出真实 recordId，
        再把平台勾选和关键词跟着重映射，保证不会写到别的行上。
        """
        no_plat = [rid for rid, f in prefs.items() if not any(f.values())]
        with_image = bool(self.img_var.get())
        with_ai = bool(self.ai_var.get())
        metadata = self.app.sched_step._pv_payload[0]

        def worker():
            stage = "匹配视频路径与记录行号"
            runlog.start_batch("写入素材与排期", {
                "计划条数": len(plan),
                "起始日期": metadata.get("base_date"),
                "天数": len(metadata.get("days") or []),
                "补主图": with_image,
                "提交AI": with_ai,
            })
            try:
                prefs_use = prefs
                kw_use = kw_pairs
                ai_use = list(ai_pairs or [])
                pend = [p for p in plan
                        if str(p.get("recordId", "")).startswith("pending:")]
                need_image = {p["recordId"]: p.get("款号", "") for p in plan if p.get("待补主图")}
                need_ai = [p["recordId"] for p in plan if p.get("待补文案")]
                if pend:
                    self.q.put(("log", f"先建行：{len(pend)} 个新视频写进主表…"))
                    self.q.put(("progress", (2, "正在匹配并写入钉钉主表…")))
                    want = {p["recordId"][len("pending:"):] for p in pend}
                    items = [it for it in scanned_items if it.abs_path in want]
                    if len(items) < len(want):
                        raise pb.BatchError(
                            f"有 {len(want) - len(items)} 个视频在扫描结果里找不到，"
                            "请重新点【生成排期并预览】")
                    res = mi.import_items(items, dry_run=False)
                    self.q.put(("log", f"新建 {res['created']} 行，更新 {len(res['updates'])} 行"))
                    rid_of = res["rid_by_path"]
                    remap: dict[str, str] = {}
                    for p in plan:
                        rid = str(p.get("recordId", ""))
                        if not rid.startswith("pending:"):
                            continue
                        real = rid_of.get(rid[len("pending:"):], "")
                        if not real:
                            raise pb.BatchError(
                                f"未核对到视频的行号：{rid[len('pending:'):]}")
                        remap[rid] = real
                        p["recordId"] = real
                    prefs_use = {remap.get(k, k): v for k, v in prefs.items()}
                    kw_use = [(remap.get(r, r), n) for r, n in kw_pairs]
                    ai_use = [(remap.get(r, r), v) for r, v in ai_use]
                    no_plat[:] = [remap.get(r, r) for r in no_plat]
                    need_image = {remap.get(k, k): v for k, v in need_image.items()}
                    need_ai = [remap.get(r, r) for r in need_ai]
                    need = {p["recordId"]: p.get("款号", "") for p in pend}
                    need_image.update(need)
                    need_ai.extend(need)
                videos_by_rid = {p["recordId"]: p.get("视频", "") for p in plan if p.get("recordId") and p.get("视频")}
                self.q.put(("log", f"媒体检查：待建行 {len(pend)} 条，待补主图 {len(need_image)} 条，待补文案 {len(need_ai)} 条"))
                media_summary = {}
                if need_image or need_ai:
                    stage = "上传主图及提交 AI 任务"
                    media_summary = self._media(need_image, need_ai, with_image, with_ai,
                                                videos=videos_by_rid)

                stage = "写入排期、关键词和 AI 标注并读回核对"
                checkpoint()
                self.q.put(("progress", (90, "正在写入定时发布并读回核对…")))
                res = pb.write_reviewed_plan(plan, kw_use, ai_use)
                self.q.put(("log", f"✅ {res['written']} 行的定时、活动关键词和 AI 标注已逐行读回核对"))
                media_warns = self._media_warnings(media_summary)
                if media_warns:
                    self.q.put(("log", f"⚠ 排期已写入，但媒体步骤未全部确认：{'、'.join(media_warns)}，请先核对钉钉主表"))
                stage = "保存本机批次及平台选择"
                if prefs_use:
                    platpref.save(prefs_use)
                    self.q.put(("log", f"✅ 平台勾选已记住 {len(prefs_use)} 行"))
                if no_plat:
                    self.q.put(("log", f"⚠ {len(no_plat)} 行一个平台都没勾，③ 发布时不会发它们"))
                batchlog.save(list(prefs_use), meta={
                    "count": len(plan), "base_date": metadata["base_date"], "days": metadata["days"],
                    "day_by_id": {row["recordId"]: row["day"] for row in plan}})
                self.q.put(("written", (plan, prefs_use, res.get("written", 0), media_summary)))
            except Exception as exc:  # noqa: BLE001
                exc.batch_diagnostic = f"排期阶段：{stage}；计划 {len(plan)} 条；任务 {len(metadata.get('days') or [])} 天"
                self.q.put(("log", "❌ 写入失败"))
                self.q.put(("log", diag.report_hint("写入表格", exc)))
                for line in diag.log_lines(exc):
                    self.q.put(("log", line))
                self.q.put(("schedule_error", ("写入失败", exc)))

        self.app.workers.start(worker, name="写入素材与排期")

    @staticmethod
    def _media_warnings(summary):
        return [f"{label} {summary[key]} {unit}" for key, label, unit in (
            ("pic_failed", "主图未确认", "行"),
            ("pic_no_source", "缺主图且视频提图失败", "行"),
            ("ai_skipped_no_pic", "因缺图跳过AI", "行"),
            ("ai_failed", "AI 未确认受理", "批"),
        ) if summary.get(key)]

    def _goto_publish(self) -> None:
        self.app._switch("publish")
        try:
            self.app.tab_publish._load_rows()
        except Exception:
            pass

    def _app_status(self, text: str, pct: int | None = None) -> None:
        self.app.status(text, pct)

    def _app_status_done(self, text: str) -> None:
        self.app.status_done(text)

    def _poll(self) -> None:
        # 连续进度消息只绘制最新值，日志与完成/错误事件仍原序处理。
        pending = None
        def progress():
            if pending is not None:
                pct, msg = pending
                self.app.status(str(msg), pct)
                if self.app.sched_step.writing:
                    self.app.sched_step.summary.configure(text=str(msg))
        try:
            for _ in range(256):
                item = self.q.get_nowait()
                kind, payload = item[0], item[1]
                if kind == "scan_prog":
                    i, n, kh = payload
                    pending = (int(i * 100 / max(1, n)), f"查对照表 {i}/{n} 款号（{kh}）…")
                    continue
                if kind == "progress":
                    pending = payload
                    continue
                progress()
                pending = None
                if kind == "log":
                    self.log.insert("end", str(payload) + "\n")
                    runlog.record("素材导入", str(payload))
                elif kind == "done":
                    self.running = False
                    self.btn_next.state(["!disabled"])
                elif kind == "scanned":
                    self._apply_scan(payload)
                elif kind == "cleanup":
                    self._show_cleanup(*payload)
                elif kind == "schedule_scanned":
                    self.app.sched_step._confirm_scan(*payload)
                elif kind == "preview":
                    self.app.sched_step._set_busy("")
                    if self.app.sched_step.inputs_changed():
                        self.app.status_done("素材或排期已更改，请重新生成")
                    else:
                        self.app.status_done("排期已生成")
                        self.app.sched_step._open_preview(payload)
                elif kind == "written":
                    if len(payload) >= 4:
                        plan, prefs_use, n, media_summary = payload[:4]
                    else:
                        plan, prefs_use, n = payload
                        media_summary = {}
                    self.app.sched_step._plan[:] = plan
                    self.app.sched_step._set_busy("")
                    self.app.sched_step._after_write(prefs_use)
                    warns = self._media_warnings(media_summary)
                    if warns:
                        tip = f"排期已写入（{n} 条），但 {'、'.join(warns)}，请先核对主表"
                        self.app.toast(tip)
                        self.app.status_done(tip)
                    else:
                        self.app.toast(f"排期已写入（{n} 条）")
                        self.app.status_done("排期已写入钉钉表格")
                elif kind == "schedule_error":
                    title, exc = payload
                    step = self.app.sched_step
                    step._set_busy("")
                    step.summary.configure(text=f"{title}：{str(exc)[:100]}")
                    self.app.status_done(f"{title}，详情见素材导入日志")
                    ui.error(self, title, diag.body(exc, title))
                elif kind == "error":
                    self.running = False
                    self.btn_next.state(["!disabled"])
                    self.app.status_done("操作失败，详情见日志")
                    ui.error(self, "操作失败", diag.body(payload, "操作失败"))
        except queue.Empty:
            pass
        try:
            progress()
            self.app.after(1 if not self.q.empty() else 50, self._poll)
        except Exception:
            pass


class _ScanRow(tk.Canvas):
    """第 3 步的一行（6 列：选 / 视频文件 / 款号 / 光合ID / 抖音ID / 状态）。"""

    _BADGE_STYLE = {
        "ok": (T.GREEN_SOFT, "#12795A"),
        "warn": (T.WARN_SOFT, T.WARN),
        "err": (T.RED_SOFT, T.RED),
    }

    def __init__(self, master, panel: ImportStep, it, iid: str):
        super().__init__(master, bg=T.CARD, highlightthickness=0, bd=0,
                         height=ImportStep.ROW_H)
        self.panel, self.it, self.iid = panel, it, iid
        self.bind("<Configure>", lambda e: self.redraw())
        self.bind("<Button-1>", self._click)
        self.bind("<Enter>", self._schedule_tip)
        self.bind("<Motion>", self._schedule_tip)
        self.bind("<Leave>", self._hide_tip)
        self.bind("<MouseWheel>", self._hide_tip)
        self.bind("<Unmap>", self._hide_tip)
        self.bind("<Destroy>", self._hide_tip)
        self.configure(cursor="hand2")

    def _tip(self) -> _HoverTip | None:
        return getattr(self.panel, "_hover_tip", None)

    def _schedule_tip(self, e) -> None:
        note = (getattr(self.it, "note", "") or "").strip()
        tip = self._tip()
        if tip is None:
            return
        if not note:
            tip.hide(self)
            return
        tip.schedule(self, note, e.x_root, e.y_root)

    def _hide_tip(self, _e=None) -> None:
        tip = self._tip()
        if tip is not None:
            tip.hide(self)

    def _geometry(self):
        W = self.winfo_width()
        pad, gap = 14, 8
        w = [52, 0, 112, 150, 150, 176]
        fixed = sum(x for x in w)
        w[1] = max(120, W - pad * 2 - (fixed - 0) - gap * 5)
        x = [pad]
        for i in range(6):
            x.append(x[-1] + w[i] + gap)
        return x, w

    def redraw(self):
        self.delete("all")
        W, H = self.winfo_width(), self.winfo_height()
        if W < 40:
            return
        x, _w = self._geometry()
        on = bool(self.panel.checked.get(self.iid))
        # 勾选框
        bx, by = x[0] + 2, H / 2 - 8.5
        if on:
            T.round_rect(self, bx, by, bx + 17, by + 17, 5, fill=T.PRIMARY, outline=T.PRIMARY)
            self.create_text(bx + 8.5, by + 9, text="✓", fill="#FFFFFF", font=T.f(11, "bold"))
        else:
            T.round_rect(self, bx, by, bx + 17, by + 17, 5, fill=T.CARD, outline="#D6D9E4")
        # 文件名 + 主图状态
        cy = H / 2
        name = self.it.name
        maxw = _w[1] - 6
        while T.text_w(name, T.f(13, "bold")) > maxw and len(name) > 6:
            name = name[:-2]
        if name != self.it.name:
            name = name + "…"
        self.create_text(x[1], cy - 9, text=name, anchor="w", fill=T.TEXT, font=T.f(13, "bold"))
        meta = ("主图已上传" if self.it.hit else "未上传主图") + "    " + _mb(self.it.size)
        self.create_text(x[1], cy + 9, text=meta, anchor="w", fill=T.T4, font=T.f(11))
        e = self.it.goods or {}
        tb = e.get("光合商品ID") or "—"
        dy = e.get("抖音商品ID") or "—"
        self.create_text(x[2], cy, text=self.it.kuanhao or "-", anchor="w", fill=T.T2,
                         font=T.f(11.8))
        self.create_text(x[3], cy, text=tb, anchor="w",
                         fill=T.T4 if tb == "—" else T.T2, font=T.f(11.8))
        self.create_text(x[4], cy, text=dy, anchor="w",
                         fill=T.T4 if dy == "—" else T.T2, font=T.f(11.8))
        # 状态胶囊（短因标签，完整说明通过鼠标悬停 tooltip 查看）
        txt, kind = _scan_status_badge(self.it)
        bg, fg = self._BADGE_STYLE.get(kind, self._BADGE_STYLE["err"])
        fnt = T.f(11.5)
        max_pill_text_w = max(48, _w[5] - 22)
        shown = txt
        while T.text_w(shown, fnt) > max_pill_text_w and len(shown) > 2:
            shown = shown[:-1]
        if shown != txt:
            shown = shown.rstrip("…") + "…"
        pw = T.text_w(shown, fnt) + 18
        px = x[5]
        T.round_rect(self, px, cy - 12, px + pw, cy + 12, 9,
                     fill=bg, outline="")
        self.create_text(px + 9, cy, text=shown, anchor="w",
                         fill=fg, font=fnt, tags=("status_text",))
        # 底部分隔线
        self.create_line(0, H - 1, W, H - 1, fill=T.LINE2)

    def _click(self, _e=None):
        self._hide_tip()
        self.panel._toggle(self.iid)


# ==================================================================== 第 4 步
class SchedStep:
    """第 4 步卡片：每日条数 + 首日 + 生成排期并预览 + 排期表。"""

    COLS = [("排序", 52), ("款号 / 标题", 150), ("发布平台", 130),
            ("活动关键词", 130), ("光合AI标注", 104), ("抖音AI标注", 104),
            ("定时发布时间", 130), ("状态", 0)]

    def __init__(self, app) -> None:
        self.app = app
        self.import_step: ImportStep = app.tab_import
        st = _load_state()
        self.n_var = tk.StringVar(value=str(st.get("per_day") or ps.PER_DAY))
        # 首日最早是明天（光合不支持当天定时）；状态文件里存的旧日期要纠正
        import datetime as _dt
        _base = str(st.get("base_date") or "")
        try:
            _d = _dt.date.fromisoformat(_base)
        except Exception:
            _d = None
        if _d is None or _d < ps.review_date():
            _base = ps.review_date().strftime("%Y-%m-%d")
        self.date_var = tk.StringVar(value=_base)
        self._plan: list[dict] = []
        self._plan_written = False
        self._pv_payload = None
        self._inputs = None
        self._busy = False
        self.writing = False

        self.card = T.Card(app.stage, pad=0, shadow=False)
        head, act = T.panel_head(
            self.card.body, "第 4 步", "定日期和条数",
            "每天使用自己的素材文件夹，07:00 起每半小时一条；抖店定时须在未来 2 小时至 14 天内")
        self.btn_write = T.Btn(act, "写入钉钉表格 →", self._primary, kind="primary")
        self.btn_write.pack(side="left")

        body = tk.Frame(self.card.body, bg=T.CARD)
        body.pack(fill="both", expand=True)

        form = tk.Frame(body, bg=T.CARD)
        form.pack(fill="x", padx=16, pady=(14, 0))
        # 每日条数
        nbox = tk.Frame(form, bg=T.CARD)
        nbox.pack(side="left")
        tk.Label(nbox, text="每日条数", bg=T.CARD, fg=T.T4, font=T.f(11.5),
                 anchor="w").pack(fill="x", pady=(0, 7))
        nrow = tk.Frame(nbox, bg=T.CARD)
        nrow.pack()
        T.Btn(nrow, "−", lambda: self._bump(-1), size="sm", padx=8).pack(side="left")
        nfix = tk.Frame(nrow, bg=T.CARD, width=56, height=28)
        nfix.pack(side="left", padx=6)
        nfix.pack_propagate(False)
        self.n_entry = tk.Entry(nfix, textvariable=self.n_var, justify="center",
                                relief="flat", bg="#FCFCFE", fg=T.T2, font=T.f(12.5),
                                highlightthickness=1, highlightbackground=T.LINE,
                                highlightcolor=T.PRIMARY_LINE, insertbackground=T.TEXT)
        self.n_entry.pack(fill="both", expand=True)
        T.Btn(nrow, "＋", lambda: self._bump(1), size="sm", padx=8).pack(side="left")
        tk.Label(form, text=f"{ps.SLOT_START.strftime('%H:%M')} 起每 {ps.SLOT_STEP_MIN} "
                            f"分钟一条（最多 {ps.MAX_PER_DAY} 条）",
                 bg=T.CARD, fg=T.T4, font=T.f(11.5)).pack(side="left", padx=(18, 0),
                                                          pady=(20, 0))
        # 首日
        dbox = tk.Frame(form, bg=T.CARD)
        dbox.pack(side="left", padx=(18, 0))
        tk.Label(dbox, text="首日", bg=T.CARD, fg=T.T4, font=T.f(11.5),
                 anchor="w").pack(fill="x", pady=(0, 7))
        drow = tk.Frame(dbox, bg=T.CARD)
        drow.pack()
        dfix = tk.Frame(drow, bg=T.CARD, width=132, height=34)
        dfix.pack(side="left")
        dfix.pack_propagate(False)
        self.date_entry = tk.Entry(dfix, textvariable=self.date_var,
                                   justify="left", relief="flat", bg="#FCFCFE", fg=T.T2,
                                   font=T.f(12.5), highlightthickness=1,
                                   highlightbackground=T.LINE,
                                   highlightcolor=T.PRIMARY_LINE, insertbackground=T.TEXT)
        self.date_entry.pack(fill="both", expand=True)
        self.date_entry.bind("<Button-1>", lambda e: self._pick_date())
        self.date_btn = T.Btn(drow, "📅", self._pick_date)
        self.date_btn.pack(side="left", padx=(6, 0))
        self.btn_plan = T.Btn(form, "生成排期并预览", self._schedule, kind="accent",
                              size="lg")
        self.btn_plan.pack(side="left", padx=(18, 0))

        note = tk.Frame(body, bg="#F4F7FE", highlightthickness=1,
                        highlightbackground="#E1E8F8", bd=0)
        note.pack(fill="x", padx=16, pady=(14, 0))
        tk.Label(note, text="光合不支持当天定时，首日最早是明天。点【生成排期并预览】可以在弹窗里看大图、"
                            "勾每个平台、分配活动关键词、核对每一条的时间。",
                 bg="#F4F7FE", fg="#3B4A66", font=T.f(11.8), anchor="w",
                 justify="left").pack(fill="x", padx=12, pady=9)

        wrap = tk.Frame(body, bg=T.CARD)
        wrap.pack(fill="both", expand=True, padx=16, pady=(8, 14))
        self.day_overview = ttk.Treeview(wrap, show="headings", columns=("date","folder","count","time"),
                                         height=3, selectmode="browse")
        for key, label, width in (("date","任务日 / 日期",165),("folder","素材文件夹",240),
                                  ("count","勾选 / 计划",110),("time","时段",280)):
            self.day_overview.heading(key, text=label)
            self.day_overview.column(key, width=width, stretch=key=="folder")
        self.day_overview.pack(fill="x")
        self.day_overview.bind("<<TreeviewSelect>>", lambda _: self._render_plan())
        top = tk.Frame(wrap, bg=T.CARD)
        top.pack(fill="x", pady=(6, 6))
        tk.Label(top, text="本次排期", bg=T.CARD, fg=T.T4, font=T.f(11.5)).pack(side="left")
        self.summary = tk.Label(top, text="还没生成", bg=T.CARD, fg=T.T4, font=T.f(11.5))
        self.summary.pack(side="left", padx=(10, 0))

        table = tk.Frame(wrap, bg=T.CARD, highlightthickness=1,
                         highlightbackground=T.LINE, bd=0)
        table.pack(fill="both", expand=True)
        self.head = T.ListHead(table, [(t, w) for t, w in self.COLS], h=30, padx=10)
        self.head.pack(fill="x", padx=(0, 9))
        self.rows = T.VScroll(table, bg=T.CARD)
        self.rows.pack(fill="both", expand=True)
        tk.Label(self.rows.inner, text="点【生成排期并预览】看会排到哪天几点",
                 bg=T.CARD, fg=T.T4, font=T.f(11.8)).pack(pady=26)

    # ---------- 动作 ----------
    def _bump(self, delta: int) -> None:
        try:
            cur = int(str(self.n_var.get()).strip())
        except ValueError:
            cur = 1
        self.n_var.set(str(max(1, min(ps.DAY_LIMIT, cur + delta))))

    def on_show(self):
        if self._pv_payload and self.inputs_changed() and not self._busy:
            self._pv_payload, self._plan_written, self._plan = None, False, []
            self._set_busy("")
            self._render_plan()
        if not hasattr(self, "_overview_traces"):
            self._overview_traces = [v.trace_add("write", lambda *_: self.on_show())
                                     for v in (self.date_var, self.n_var)]
        try:
            n = int(self.n_var.get())
            base = ps.review_date(self.date_var.get())
            if not 1 <= n <= ps.MAX_PER_DAY:
                return
        except (ValueError, ps.ScheduleError):
            return
        sources = self.import_step.sources()
        for iid in self.day_overview.get_children()[len(sources):]:
            self.day_overview.delete(iid)
        for i, (folder, chosen) in enumerate(sources):
            day = base + timedelta(days=i*((n*ps.SLOT_STEP_MIN+1439)//1440))
            values = (f"第 {i+1} 天 · {day}", folder, f"{len(chosen) if chosen is not None else '待扫描'} / {n}",
                      ps.range_text(n))
            if self.day_overview.exists(str(i+1)):
                self.day_overview.item(str(i+1), values=values)
            else:
                self.day_overview.insert("", "end", iid=str(i+1), values=values)
        if not self.day_overview.selection():
            self.day_overview.selection_set("1")

    def _pick_date(self) -> None:
        from .datepicker import DatePicker
        DatePicker(self.app, self.date_var, min_date=ps.review_date(),
                   anchor=self.date_btn)

    def _schedule(self) -> None:
        if self._busy or self.import_step.running or self.app.tab_publish.running or self.app.review_step.saving:
            self.app.toast("请等当前任务完成后再生成排期")
            return
        sources = self.import_step.sources()
        try:
            per_day = int(str(self.n_var.get()).strip())
        except ValueError:
            ui.warn(self.import_step, "条数不对", "每日条数要填数字")
            return
        base = self.date_var.get().strip()
        if not 1 <= per_day <= ps.MAX_PER_DAY:
            ui.warn(self.import_step, "条数不对", f"每日条数须在 1–{ps.MAX_PER_DAY} 之间")
            return
        self._inputs = (sources, self.n_var.get(), self.date_var.get())
        self._pv_payload = None
        self._plan_written = False
        self._plan = []
        self._render_plan()
        self._set_busy("扫描中…")
        self.app.status("正在读取素材文件夹…")

        def scan():
            try:
                groups, seen = [], set()
                index = pb.existing_index()
                for i, (folder, selected) in enumerate(sources, 1):
                    checkpoint()
                    path = Path(folder)
                    if not folder or not path.is_dir():
                        raise pb.BatchError(f"第 {i} 天的文件夹不可达：{folder or '未选择'}")
                    real = path.resolve()
                    if real in seen:
                        raise pb.BatchError(f"第 {i} 天重复使用文件夹：{folder}")
                    seen.add(real)
                    items = self.import_step._scan_unpublished(folder, index)
                    if selected is not None:
                        items = [it for it in items if it.abs_path in selected]
                    groups.append((folder, items))
            except Exception as exc:
                self.import_step.q.put(("log", f"读取文件夹失败：{exc}"))
                self.import_step.q.put(("schedule_error", ("读取文件夹失败", exc)))
                return
            self.import_step.q.put(("schedule_scanned", (groups, per_day, base, index)))

        self.app.workers.start(scan, name="扫描排期文件夹")

    def _set_busy(self, label: str, *, writing: bool = False) -> None:
        self._busy = bool(label)
        self.writing = writing
        state = ["disabled"] if label else ["!disabled"]
        self.btn_plan.state(state)
        self.btn_write.state(state)
        self.btn_write.set_text(label or ("下一步：检查内容 →" if self._plan_written else "写入钉钉表格 →"))

    def inputs_changed(self):
        return self._inputs != (self.import_step.sources(), self.n_var.get(), self.date_var.get())

    def _confirm_scan(self, groups, per_day, base, index) -> None:
        if self.app.workers.stop.is_set() is True:
            return
        cleaned = {folder for folder, _ in groups if Path(folder) in self.import_step.cleaned_folders}
        extra = []
        for i, (folder, items) in enumerate(groups, 1):
            chk = pb.check_count(len(items), per_day)
            if not chk["enough"] and folder not in cleaned:
                self._set_busy("")
                self.app.status_done("视频不足")
                ui.error(self.import_step, f"第 {i} 天视频不足", f"{folder}\n{chk['message']}")
                return
            if chk["kind"] == "over":
                extra.append(f"第 {i} 天：{len(items)} 条")
        if not any(items for _, items in groups):
            self._set_busy("")
            self.summary.configure(text="没有待排期的视频")
            self.app.status_done("没有待排期的视频")
            return
        if extra and not ui.confirm(self.import_step, "确认取前几条",
                                   "；".join(extra) + f"\n各文件夹只取前 {per_day} 条可排视频，是否继续？"):
            self._set_busy("")
            self.app.status_done("已取消生成排期")
            return
        _save_state({"folder": groups[0][0], "per_day": per_day, "base_date": base})
        self.app.status("生成排期：扫文件夹 → 查对应表 → 算时间 → 取预览图…")
        self.app.workers.start(self._worker, (groups, per_day, base, index, cleaned), name="生成排期预览")

    def _worker(self, groups: list, per_day: int, base: str, index, cleaned) -> None:
        q = self.import_step.q
        try:
            items = [item for _, videos in groups for item in videos]
            q.put(("log", f"{len(groups)} 天，共 {len(items)} 个视频，正在查「商品对应表」…"))
            goods = mi.resolve_goods(
                items, progress=lambda i, n, kh: q.put(("scan_prog", (i, n, kh))))
            mi.annotate(items, goods)
            res = pb.build_days(groups, per_day, base, index, cleaned_folders=cleaned)
            # 只读回本批要排的这些行
            kuanhaos = [p.get("款号", "") for p in res["plan"]]
            videos_by_kh = {}
            for p in res["plan"]:
                kh = (p.get("款号") or "").strip().upper()
                if kh and p.get("视频") and kh not in videos_by_kh:
                    videos_by_kh[kh] = p["视频"]
            imgs = thumbs.prepare_cover(kuanhaos, 96, 128, videos=videos_by_kh)
            checkpoint()
            try:
                names = [n for n in dict.fromkeys(activity.names()) if n]
            except Exception:
                names = []
            q.put(("preview", (res, {k: (str(v) if v else None) for k, v in imgs.items()},
                                names, items)))
        except Exception as exc:  # noqa: BLE001
            q.put(("log", "❌ 生成排期失败"))
            for line in diag.log_lines(exc):
                q.put(("log", line))
            q.put(("schedule_error", ("生成排期失败", exc)))

    def _primary(self) -> None:
        if self._busy:
            return
        if self.inputs_changed():
            self._schedule()
            return
        if self._plan_written:
            self.app.after_step(4, 5)
            return
        if self._plan and self._pv_payload:
            self._open_preview(self._pv_payload)
            return
        self._schedule()

    def _open_preview(self, payload) -> None:
        if self.app.workers.stop.is_set():
            return
        res, imgs = payload[0], payload[1]
        names = payload[2] if len(payload) > 2 else None
        if payload is not self._pv_payload:
            self._plan_written = False
            self.btn_write.set_text("写入钉钉表格 →")
        self._plan = res["plan"]
        self._pv_payload = payload
        self._render_plan()
        SchedPreview(self, res, imgs, names).show()

    def _render_plan(self) -> None:
        for w in self.rows.inner.winfo_children():
            w.destroy()
        if not self._plan:
            tk.Label(self.rows.inner, text="点【生成排期并预览】看会排到哪天几点",
                     bg=T.CARD, fg=T.T4, font=T.f(11.8)).pack(pady=26)
            self.summary.configure(text="还没生成")
            return
        selected = int((self.day_overview.selection() or ("1",))[0])
        for i, p in enumerate(self._plan):
            if p.get("day",1) == selected:
                _PlanRow(self.rows.inner, p, self._plan_written, i).pack(fill="x")
        a, b = self._plan[0].get("text", ""), self._plan[-1].get("text", "")
        self.summary.configure(text=f"{len(self._plan)} 条：{a} → {b}（每 30 分钟一条）")

    def _after_write(self, prefs: dict) -> None:
        self.app.review_step._loaded_once = False
        self._plan_written = True
        publish = self.app.tab_publish
        publish.needs_reload = True
        publish.checked.clear()
        publish.all_rows_var.set(False)
        publish.chk_all.set(False)
        self.btn_write.set_text("下一步：检查内容 →")
        self.btn_write.set_command(self._primary)
        self._render_plan()
        # 平台闸同步：这次写了哪些平台，后面所有步骤就只发这些
        for key in ("tmall", "douyin"):
            any_on = any(bool(f.get(key)) for f in prefs.values()) if prefs else True
            self.app.plat[key] = any_on
        self.app.refresh_chips()
        try:
            self.app.tab_publish.reload_prefs()
        except Exception:
            pass


class _PlanRow(tk.Canvas):
    COLS = SchedStep.COLS

    def __init__(self, master, plan: dict, written: bool, idx: int):
        super().__init__(master, bg=T.CARD if idx % 2 == 0 else "#FAFAFC",
                         highlightthickness=0, bd=0, height=44)
        self.p, self.written, self.idx = plan, written, idx
        self.bind("<Configure>", lambda e: self.redraw())

    def redraw(self):
        self.delete("all")
        W, H = self.winfo_width(), self.winfo_height()
        if W < 40:
            return
        pad, gap = 10, 8
        widths = [52, 150, 130, 130, 104, 104, 130, 0]
        widths[7] = max(60, W - pad * 2 - sum(widths[:7]) - gap * 7)
        x = [pad]
        for i in range(8):
            x.append(x[-1] + widths[i] + gap)
        cy = H / 2
        p = self.p
        self.create_text(x[0], cy, text=str(p.get("排序", "")), anchor="w", fill=T.T2,
                         font=T.fm(11.8))
        self.create_text(x[1], cy - 8, text=p.get("款号") or "-", anchor="w", fill=T.TEXT,
                         font=T.f(12, "bold"))
        title = (p.get("标题") or "")
        while T.text_w(title, T.f(11.5)) > widths[1] - 6 and len(title) > 4:
            title = title[:-2]
        self.create_text(x[1], cy + 9,
                         text=title + ("…" if title != (p.get("标题") or "") else ""),
                         anchor="w", fill=T.T4, font=T.f(11.5))
        plats = " / ".join([n for n, on in (("光合", p.get("tmall")), ("抖音", p.get("douyin")))
                            if on]) or "—"
        self.create_text(x[2], cy, text=plats, anchor="w", fill=T.T2, font=T.f(11.8))
        self.create_text(x[3], cy, text=(p.get("关键词") or "").strip() or "—", anchor="w",
                         fill=T.T2, font=T.f(11.8))
        # 两列 AI 标注（光合 / 抖音 各一列，和主表字段一一对应）
        for i, key in enumerate(("tmall", "douyin")):
            on = bool(p.get("_ai_t" if key == "tmall" else "_ai_d"))
            txt = "需要标注" if on else "不标注"
            self.create_text(x[4 + i], cy, text=txt, anchor="w",
                             fill="#B45309" if on else T.T4, font=T.f(11.8, "bold" if on else ""))
        self.create_text(x[6], cy, text=p.get("text", ""), anchor="w",
                         fill=T.T2, font=T.f(11.8))
        txt = "已写入" if self.written else "待写入"
        fnt = T.f(10.5)
        pw = T.text_w(txt, fnt) + 16
        T.round_rect(self, x[7], cy - 10, x[7] + pw, cy + 10, 9,
                     fill=T.GREEN_SOFT if self.written else T.PRIMARY_SOFT, outline="")
        self.create_text(x[7] + 8, cy, text=txt, anchor="w",
                         fill="#12795A" if self.written else T.PRIMARY, font=fnt)
        self.create_line(10, H - 1, W - 10, H - 1, fill=T.LINE2)


# ==================================================================== 排期预览弹窗
class SchedPreview(T.Modal):
    """1176×752 的排期预览：看大图、勾平台、分配关键词、核对时间。

    性能：图片按款号缓存、行控件只建一次；勾平台/批量只重画对应的小方块，
    不再整表重建（26 行整表重建约 300 个控件，点一下要卡半秒）。
    """

    def __init__(self, step: SchedStep, res: dict, imgs: dict, names=None):
        width = min(1680, step.app.winfo_screenwidth()-32)
        height = min(1040, step.app.winfo_screenheight()-84)
        super().__init__(step.app, width, height, mask=True)
        self.step = step
        self.app = step.app
        self.res, self.imgs = res, imgs
        self.plan = [p.copy() for p in res["plan"]]
        self.visible = self.plan
        self.days = res.get("days") or [{"label": "第 1 天", "folder": ""}]
        self._view_job = None
        self._img_cache: dict[str, object] = {}
        self._rowrefs: list[dict] = []
        saved = platpref.load()
        if names is None:
            try:
                names = [n for n in dict.fromkeys(activity.names()) if n]
            except Exception:
                names = []
        self._kw_names = list(names)

        for p in self.plan:
            rid = p.get("recordId", "")
            pref = saved.get(rid) or {}
            dy_ok = bool(p.get("抖音可发"))
            p.setdefault("_tmall", bool(pref.get("tmall", True)))
            p.setdefault("_douyin", bool(pref.get("douyin", dy_ok)) and dy_ok)
            p["_dy_ok"] = dy_ok
            p.setdefault("_kw", (p.get("关键词") or "").strip())
            p.setdefault("_ai_t", False)
            p["_ai_d"] = bool(p.get("_ai_d")) and dy_ok

        self._kw_menu = tk.Menu(self, tearoff=0)
        for name in ["（空）"] + self._kw_names:
            self._kw_menu.add_command(label=name,
                                      command=lambda n=name: self._pick_kw(n))
        self._kw_target = None
        self._build_head_bar()
        self._build_table()
        self._build_foot()
        self._start_render()

    # ---------- 头部 + 工具行 ----------
    def show(self):
        super().show()
        x = max(0, min(self.winfo_x(), self.winfo_screenwidth()-self._mw))
        y = max(0, min(self.winfo_y(), self.winfo_screenheight()-self._mh-46))
        self.geometry(f"+{x}+{y}")

    def _build_head_bar(self):
        head = tk.Frame(self.body, bg=T.CARD)
        head.pack(fill="x", padx=18, pady=(15, 10))
        n = len(self.plan)
        a, b = self.plan[0].get("text", ""), self.plan[-1].get("text", "")
        title = tk.Frame(head, bg=T.CARD)
        title.pack(fill="x")
        tk.Label(title, text=f"定时排期预览 · {n} 条 · 首日 {self.res['base_date']}",
                 bg=T.CARD, fg=T.TEXT, font=T.f(15.5, "bold"), anchor="w").pack(side="left")
        x = tk.Label(title, text="✕", bg="#F6F7FA", fg=T.T2, font=T.f(13), width=3,
                     pady=3, cursor="hand2")
        x.pack(side="right")
        x.bind("<Button-1>", lambda e: self.close())
        T.Btn(title, "一键设置所有天数", self._global_settings, kind="primary").pack(side="right", padx=10)
        tk.Label(head, text=f"{n} 条：{a} → {b}（每 30 分钟一条）", bg=T.CARD, fg=T.T4,
                 font=T.f(11.8), anchor="w").pack(fill="x", pady=(4, 0))
        tk.Label(head, text="确认后写入主表「定时发布」；平台勾选决定 ③ 发布时发哪几个平台；"
                            "AI 标注写「光合AI标注 / 抖音AI标注」两列（只写和表里不一样的）。",
                 bg=T.CARD, fg=T.T4, font=T.f(11.8), anchor="w").pack(fill="x", pady=(4, 0))
        tk.Frame(self.body, bg=T.LINE2, height=1).pack(fill="x")
        # 标题区可拖动（无系统标题栏）
        self.make_draggable(head, title)
        nav = tk.Frame(self.body, bg=T.CARD)
        nav.pack(fill="x", padx=16, pady=4)
        self.day_buttons = []
        columns = max(4, self._cw // 150)
        per_day = self.res.get("per_day", n)
        for i, caption in enumerate(["全部天数"] + [
                f"{day['label']}\n{Path(day['folder']).name[:12]} · {day.get('count', per_day)} 条"
                for day in self.days]):
            b = tk.Button(nav, text=caption, relief="flat", font=T.f(10), bd=0, cursor="hand2",
                          command=lambda day=i: self._filter_day(day),
                          bg=T.PRIMARY if i == 0 else T.LINE2, fg="white" if i == 0 else T.T2)
            b.grid(row=i//columns, column=i%columns, padx=2, pady=1, sticky="ew")
            nav.columnconfigure(i%columns, weight=1, uniform="day")
            self.day_buttons.append(b)

        sbar = tk.Frame(self.body, bg=T.CARD)
        sbar.pack(fill="x", padx=18, pady=(0, 11))
        tk.Label(sbar, text="平台：", bg=T.CARD, fg=T.T3, font=T.f(12)).pack(side="left")
        for txt, fn in (("全选光合", lambda: self._set_plats("tmall", True)),
                        ("全选抖音", lambda: self._set_plats("douyin", True)),
                        ("只发光合", self._only_tmall),
                        ("清空平台", lambda: self._set_plats("", False))):
            T.Btn(sbar, txt, fn, size="sm").pack(side="left", padx=(0, 8))
        tk.Label(sbar, text="AI 标注：", bg=T.CARD, fg="#B45309", font=T.f(12)
                 ).pack(side="left", padx=(16, 0))
        T.Btn(sbar, "全部标注", lambda: self._set_ai(True), size="sm").pack(side="left", padx=(0, 8))
        T.Btn(sbar, "全部不标注", lambda: self._set_ai(False), size="sm").pack(side="left")
        self.ai_stat = tk.Label(sbar, text="", bg=T.CARD, fg=T.T4, font=T.f(11.5))
        self.ai_stat.pack(side="left", padx=(10, 0))
        sbar = tk.Frame(self.body, bg=T.CARD)
        sbar.pack(fill="x", padx=18, pady=(0, 5))
        tk.Label(sbar, text="活动关键词：", bg=T.CARD, fg=T.T3, font=T.f(12)
                 ).pack(side="left", padx=(16, 0))
        self.kw_box = ttk.Combobox(sbar, state="readonly", width=14,
                                   values=["（空）"] + self._kw_names)
        self.kw_box.current(0)
        self.kw_box.pack(side="left", padx=(0, 6))
        T.Btn(sbar, "全部设为这个", self._kw_all, size="sm").pack(side="left", padx=(0, 8))
        T.Btn(sbar, "按顺序轮流分配", self._kw_round, size="sm").pack(side="left")
        self.only_empty = T.Check(sbar, "只改空着的行", value=True)
        self.only_empty.pack(side="left", padx=(10, 0))
        tk.Frame(self.body, bg=T.LINE2, height=1).pack(fill="x")

    # ---------- 表头 + 表体 ----------
    HEAD = [("排序", 46), ("图片", 112), ("款号 / 标题", 0), ("发布平台", 132),
            ("光合AI标注", 100), ("抖音AI标注", 100), ("活动关键词", 170),
            ("定时发布时间", 140)]

    def _build_table(self):
        area = tk.Frame(self.body, bg=T.CARD)
        area.pack(fill="both", expand=True, padx=18, pady=(0, 8))
        head = tk.Frame(area, bg=T.HEAD_BG, height=30)
        head.pack(fill="x")
        head.grid_propagate(False)
        for col, (txt, w) in enumerate(self.HEAD):
            lbl = tk.Label(head, text=txt, bg=T.HEAD_BG,
                           fg="#B45309" if "AI标注" in txt else T.HEAD_FG,
                           font=T.f(11, "bold"), anchor="w")
            head.columnconfigure(col, minsize=w, weight=int(w == 0))
            lbl.grid(row=0, column=col, sticky="w", padx=(8,0))
        self.viewport = tk.Canvas(area, bd=0, highlightthickness=0, bg=T.CARD, yscrollincrement=24)
        self.scrollbar = ttk.Scrollbar(area, orient="vertical", command=self.viewport.yview)
        self.scrollbar.pack(side="right", fill="y")
        self.viewport.pack(side="left", fill="both", expand=True)
        self.viewport.configure(yscrollcommand=self._queue_view)
        self.viewport.bind("<Configure>", lambda _: self._queue_view())
        self.bind("<MouseWheel>", lambda e: self.viewport.yview_scroll(-int(e.delta/120)*3, "units"))

    def _build_foot(self):
        tk.Frame(self.body, bg=T.LINE2, height=1).pack(fill="x", side="bottom")
        foot = tk.Frame(self.body, bg="#FCFCFE")
        foot.pack(fill="x", side="bottom")
        inner = tk.Frame(foot, bg="#FCFCFE")
        inner.pack(fill="x", padx=18, pady=12)
        self.btn_write = T.Btn(inner, "写入表格", self._write, kind="accent", size="md",
                               padx=26)
        self.btn_write.pack(side="right")
        T.Btn(inner, "取消", self.close).pack(side="right", padx=(0, 8))

    # ---------- 渲染（分批，先出窗口再填行） ----------
    def _filter_day(self, day):
        self.visible = [p for p in self.plan if p.get("day", 1) == day] if day else self.plan
        for i, b in enumerate(self.day_buttons):
            b.configure(bg=T.PRIMARY if i == day else T.LINE2, fg="white" if i == day else T.T2)
        self._start_render()

    def _start_render(self):
        for ref in self._rowrefs:
            self.viewport.delete(ref["window"])
            ref["frame"].destroy()
        self._rowrefs.clear()
        # 只创建视口附近的控件，31×96 条也能直接滚到最后一天。
        self.viewport.configure(scrollregion=(0, 0, 1, len(self.visible)*144))
        self.viewport.yview_moveto(0)
        self._queue_view()
        self._update_stat()

    def _queue_view(self, *fractions):
        if fractions:
            self.scrollbar.set(*fractions)
        if self._view_job is None:
            self._view_job = self.after_idle(self._draw_view)

    def _draw_view(self):
        self._view_job = None
        canvas = self.viewport
        start = max(0, int(canvas.canvasy(0))//144 - 1)
        end = min(len(self.visible), int(canvas.canvasy(canvas.winfo_height()))//144 + 3)
        keep = []
        for ref in self._rowrefs:
            if start <= ref["index"] < end:
                canvas.itemconfigure(ref["window"], width=canvas.winfo_width())
                keep.append(ref)
            else:
                canvas.delete(ref["window"])
                ref["frame"].destroy()
        self._rowrefs = keep
        drawn = {ref["index"] for ref in keep}
        for i in range(start, end):
            if i not in drawn:
                row = self._row(self.visible[i], i)
                self._rowrefs[-1]["window"] = canvas.create_window(
                    0, i*144, window=row, anchor="nw", width=canvas.winfo_width(), height=144)

    def _img(self, kh: str):
        kh = (kh or "").strip()
        if kh in self._img_cache:
            return self._img_cache[kh]
        img = None
        path = self.imgs.get(kh)
        if path and Path(path).is_file():
            try:
                img = tk.PhotoImage(file=path)
            except Exception:
                img = None
        self._img_cache[kh] = img
        return img

    def _row(self, p: dict, idx: int) -> tk.Frame:
        bg = T.CARD if idx % 2 == 0 else "#FAFAFC"
        row = tk.Frame(self.viewport, bg=bg, height=144)
        row.pack_propagate(False)
        for col, w in ((0, 46), (1, 112), (3, 132), (4, 100), (5, 100),
                       (6, 170), (7, 140)):
            row.grid_columnconfigure(col, minsize=w, weight=0)
        row.grid_columnconfigure(2, weight=1)
        row.grid_rowconfigure(0, weight=1)

        tk.Label(row, text=str(p.get("排序", "")), bg=bg, fg=T.T3, font=T.fm(12),
                 anchor="nw").grid(row=0, column=0, sticky="nw", padx=(8, 0), pady=12)

        cell = tk.Frame(row, bg=bg, width=112, height=144)
        cell.grid(row=0, column=1, sticky="nw")
        cell.grid_propagate(False)
        img = self._img(p.get("款号", ""))
        if img is not None:
            lb = tk.Label(cell, image=img, bg=bg, bd=0, cursor="hand2")
            lb.place(x=0, y=8)
            lb.bind("<Button-1>", lambda e, s=self.imgs.get(p.get("款号", "")):
                    self._open_image(s))
        else:
            ph = tk.Frame(cell, bg="#F5F6FA", width=96, height=128)
            ph.place(x=0, y=8)
            ph.pack_propagate(False)
            tk.Label(ph, text="无图\n(款号缺主图)", bg="#F5F6FA", fg=T.T4, font=T.f(11),
                     justify="center").pack(expand=True)

        info = tk.Frame(row, bg=bg)
        info.grid(row=0, column=2, sticky="nsew", padx=(8, 0), pady=10)
        tk.Label(info, text=p.get("款号") or "-", bg=bg, fg=T.TEXT, font=T.f(12, "bold"),
                 anchor="w").pack(fill="x")
        tk.Label(info, text=p.get("标题") or "", bg=bg, fg=T.T3, font=T.f(11.5),
                 anchor="w", justify="left", wraplength=330).pack(fill="x", pady=(2, 0))
        tk.Label(info, text=f"第 {p.get('day', 1)} 天 · {Path(p.get('视频', '')).name}",
                 bg=bg, fg=T.T4, font=T.f(10), anchor="w", wraplength=270).pack(fill="x")

        plats = tk.Frame(row, bg=bg)
        plats.grid(row=0, column=3, sticky="nw", pady=10)
        cv_t = self._mk_pcb(plats, p, "tmall", "光合", True)
        cv_t.pack(anchor="w")
        lbl_dy = "抖音" if p["_dy_ok"] else "抖音（无商品ID）"
        cv_d = self._mk_pcb(plats, p, "douyin", lbl_dy, bool(p["_dy_ok"]))
        cv_d.pack(anchor="w", pady=(2, 0))

        # 两列 AI 标注：光合 / 抖音 各一列，跟平台可用性联动
        ai_t = tk.Frame(row, bg=bg)
        ai_t.grid(row=0, column=4, sticky="nw", pady=10)
        cv_at = self._mk_aib(ai_t, p, "tmall", "标注含AI生成", True)
        cv_at.pack(anchor="w")
        ai_d = tk.Frame(row, bg=bg)
        ai_d.grid(row=0, column=5, sticky="nw", pady=10)
        cv_ad = self._mk_aib(ai_d, p, "douyin", "标注含AI生成", bool(p["_dy_ok"]))
        cv_ad.pack(anchor="w")

        kwf = tk.Frame(row, bg=bg)
        kwf.grid(row=0, column=6, sticky="nw", pady=12)
        cb = tk.Canvas(kwf, width=160, height=28, bg=bg, highlightthickness=0, bd=0,
                       cursor="hand2")
        cb.pack(anchor="w")
        _paint_kw(cb, p["_kw"])
        cb.bind("<Button-1>", lambda e, p=p, cv=cb: self._open_kw_menu(p, cv))

        tk.Label(row, text=p.get("text", ""), bg=bg, fg=T.T2, font=T.f(11.8),
                 anchor="w").grid(row=0, column=7, sticky="nw", pady=12, padx=(0, 8))

        tk.Frame(row, bg=T.LINE2, height=1).grid(row=1, column=0, columnspan=8, sticky="ew")
        self._rowrefs.append({"p": p, "index": idx, "frame": row, "tm": cv_t, "dy": cv_d, "kw": cb,
                              "lbl_t": "光合", "lbl_d": lbl_dy, "dy_ok": bool(p["_dy_ok"]),
                              "ai_t": cv_at, "ai_d": cv_ad})
        return row

    # ---------- 平台小方块 ----------
    def _mk_pcb(self, parent, p, key, label, enabled) -> tk.Canvas:
        fnt = T.f(12)
        w = 16 + 6 + T.text_w(label, fnt)
        cv = tk.Canvas(parent, bg=parent["bg"], highlightthickness=0, bd=0, width=w,
                       height=22)
        self._paint_pcb(cv, p, key, label, enabled)
        if enabled:
            cv.configure(cursor="hand2")
            cv.bind("<Button-1>", lambda e: self._toggle_plat(p, key))
        return cv

    def _paint_pcb(self, cv, p, key, label, enabled):
        cv.delete("all")
        fnt = T.f(12)
        on = bool(p["_" + key]) if enabled else False
        if enabled:
            T.round_rect(cv, 0, 4, 14, 18, 4, fill=T.PRIMARY if on else T.CARD,
                         outline=T.PRIMARY if on else "#D6D9E4")
            if on:
                cv.create_text(7, 11, text="✓", fill="#FFFFFF", font=T.f(9, "bold"))
            cv.create_text(20, 11, text=label, anchor="w", fill=T.T2, font=fnt)
        else:
            T.round_rect(cv, 0, 4, 14, 18, 4, fill="#F1F2F7", outline="#E3E5EE")
            cv.create_text(20, 11, text=label, anchor="w", fill="#B9BDC9", font=fnt)

    def _toggle_plat(self, p, key):
        if key == "douyin" and not p["_dy_ok"]:
            return
        p["_" + key] = not p["_" + key]
        self._repaint_row(p)

    def _repaint_row(self, p):
        for ref in self._rowrefs:
            if ref["p"] is p:
                self._paint_pcb(ref["tm"], p, "tmall", ref["lbl_t"], True)
                self._paint_pcb(ref["dy"], p, "douyin", ref["lbl_d"], ref["dy_ok"])
                return

    def _repaint_all(self):
        for ref in self._rowrefs:
            p = ref["p"]
            self._paint_pcb(ref["tm"], p, "tmall", ref["lbl_t"], True)
            self._paint_pcb(ref["dy"], p, "douyin", ref["lbl_d"], ref["dy_ok"])

    def _mk_aib(self, parent, p, key, label, enabled) -> tk.Canvas:
        fnt = T.f(11.5)
        w = 16 + 6 + T.text_w(label, fnt)
        cv = tk.Canvas(parent, bg=parent["bg"], highlightthickness=0, bd=0, width=w,
                       height=22)
        self._paint_aib(cv, p, key, label, enabled)
        if enabled:
            cv.configure(cursor="hand2")
            cv.bind("<Button-1>", lambda e, p=p, k=key: self._toggle_ai(p, k))
        return cv

    def _paint_aib(self, cv, p, key, label, enabled):
        """AI 标注方块：勾上=橙色（和平台的紫色区分开）。"""
        cv.delete("all")
        sk = "_ai_t" if key == "tmall" else "_ai_d"
        on = bool(p.get(sk)) if enabled else False
        if enabled:
            T.round_rect(cv, 0, 4, 14, 18, 4, fill=T.ORANGE if on else T.CARD,
                         outline=T.ORANGE if on else "#F0C89A")
            if on:
                cv.create_text(7, 11, text="✓", fill="#FFFFFF", font=T.f(9, "bold"))
            cv.create_text(20, 11, text=label, anchor="w",
                           fill="#B45309" if on else T.T2, font=T.f(11.5))
        else:
            T.round_rect(cv, 0, 4, 14, 18, 4, fill="#F1F2F7", outline="#E3E5EE")
            cv.create_text(20, 11, text="抖音不可发", anchor="w", fill="#B9BDC9",
                           font=T.f(11.5))

    def _toggle_ai(self, p, key):
        if key == "douyin" and not p["_dy_ok"]:
            self.app.toast("这一行抖音发不了，不用标抖音那列")
            return
        sk = "_ai_t" if key == "tmall" else "_ai_d"
        p[sk] = not bool(p.get(sk))
        self._repaint_ai(p)
        self._update_stat()

    def _repaint_ai(self, p):
        for ref in self._rowrefs:
            if ref["p"] is p:
                self._paint_aib(ref["ai_t"], p, "tmall", "标注含AI生成", True)
                self._paint_aib(ref["ai_d"], p, "douyin", "标注含AI生成",
                                bool(p["_dy_ok"]))
                return

    def _set_ai(self, val: bool):
        for p in self.visible:
            p["_ai_t"] = bool(val)
            p["_ai_d"] = bool(val) and bool(p["_dy_ok"])
        for ref in self._rowrefs:
            p = ref["p"]
            self._paint_aib(ref["ai_t"], p, "tmall", "标注含AI生成", True)
            self._paint_aib(ref["ai_d"], p, "douyin", "标注含AI生成", bool(p["_dy_ok"]))
        self._update_stat()

    def _update_stat(self):
        try:
            t = sum(1 for p in self.visible if p.get("_ai_t"))
            d = sum(1 for p in self.visible if p.get("_ai_d"))
            scope = "全部天数" if self.visible is self.plan else f"第 {self.visible[0]['day']} 天"
            self.ai_stat.configure(text=f"{scope} · {len(self.visible)} 条｜光合标注 {t} · 抖音标注 {d}")
        except Exception:
            pass

    # ---------- 批量 ----------
    def _set_plats(self, key: str, val: bool):
        for p in self.visible:
            if key in ("", "tmall"):
                p["_tmall"] = val
            if key in ("", "douyin") and p["_dy_ok"]:
                p["_douyin"] = val
        self._repaint_all()

    def _only_tmall(self):
        for p in self.visible:
            p["_tmall"] = True
            p["_douyin"] = False
        self._repaint_all()

    def _open_kw_menu(self, p, cv):
        self._kw_target = (p, cv)
        try:
            self._kw_menu.tk_popup(cv.winfo_rootx(), cv.winfo_rooty() + 28)
        finally:
            self._kw_menu.grab_release()

    def _pick_kw(self, name: str):
        if not self._kw_target:
            return
        p, cv = self._kw_target
        p["_kw"] = "" if name == "（空）" else name
        _paint_kw(cv, p["_kw"])

    def _kw_value(self) -> str:
        v = self.kw_box.get()
        return "" if v == "（空）" else v

    def _kw_all(self):
        name = self._kw_value()
        if not name:
            self.app.toast("先在上面下拉里选一个活动关键词")
            return
        self._assign_keywords(self.visible, [name], self.only_empty.get())

    def _kw_round(self):
        pool = [n for n in self._kw_names if n]
        if not pool:
            self.app.toast("表里「活动关键词」没有选项")
            return
        self._assign_keywords(self.visible, pool, self.only_empty.get())

    def _assign_keywords(self, rows, pool, empty_only):
        targets = (p for p in rows if not empty_only or not p["_kw"])
        for i, p in enumerate(targets):
            p["_kw"] = pool[i % len(pool)]
        for ref in self._rowrefs:
            _paint_kw(ref["kw"], ref["p"]["_kw"])

    def _global_settings(self):
        dialog = T.Modal(self, 540, 420, mask=False, title="一键设置所有天数",
                         subtitle=[f"应用范围：全部 {len(self.days)} 天，共 {len(self.plan)} 条视频。"])
        fields = {}
        def choice(label, options):
            line = tk.Frame(dialog.body, bg=T.CARD)
            line.pack(fill="x", padx=24, pady=4)
            tk.Label(line, text=label, width=14, anchor="w", bg=T.CARD).pack(side="left")
            box = ttk.Combobox(line, state="readonly", values=["保持原设置", *options], width=24)
            box.current(0)
            box.pack(side="left")
            return box
        for key, label in (("_ai_t", "光合 AI 标注"), ("_ai_d", "抖音 AI 标注"),
                           ("_tmall", "光合平台"), ("_douyin", "抖音平台")):
            fields[key] = choice(label, ["标注", "不标注"] if key.startswith("_ai") else ["发布", "不发布"])
        kw = choice("活动关键词", ["按顺序轮流分配", *self._kw_names])
        empty = T.Check(dialog.body, "只改空着的关键词", value=True)
        empty.pack(anchor="w", padx=24, pady=4)
        tk.Label(dialog.body, text="不可发抖音的行自动跳过抖音设置。", bg=T.CARD, fg=T.T4).pack(anchor="w", padx=24)
        def apply():
            if kw.current() == 1 and not self._kw_names:
                self.app.toast("表里没有活动关键词可分配")
                return
            for key, box in fields.items():
                if box.current():
                    on = box.current() == 1
                    for p in self.plan:
                        p[key] = on and (key not in ("_douyin", "_ai_d") or p["_dy_ok"])
            if kw.current():
                self._assign_keywords(self.plan, self._kw_names if kw.current()==1 else [kw.get()], empty.get())
            self._repaint_all()
            for ref in self._rowrefs:
                self._repaint_ai(ref["p"])
            self._update_stat()
            dialog.close()
            self.app.toast(f"已应用到全部 {len(self.days)} 天，点【写入表格】后保存")
        buttons = tk.Frame(dialog.body, bg=T.CARD)
        buttons.pack(fill="x", padx=22, pady=12)
        submit = T.Btn(buttons, f"应用到全部 {len(self.days)} 天", apply, kind="primary")
        submit.pack(side="right")
        submit.state(["disabled"])
        choices = [*fields.values(), kw]
        def enable_submit(_event):
            submit.state(["!disabled"] if any(box.current() for box in choices) else ["disabled"])
        for box in choices:
            box.bind("<<ComboboxSelected>>", enable_submit)
        T.Btn(buttons, "取消", dialog.close).pack(side="right", padx=8)
        dialog.show()
        self.wait_window(dialog)
        if self.winfo_exists():
            self.grab_set()

    def _open_image(self, src: str):
        if not src:
            return
        try:
            os.startfile(str(src))
        except Exception as exc:  # noqa: BLE001
            ui.warn(self, "打不开图片", diag.body(exc, "打不开图片"))

    # ---------- 写入 ----------
    def _write(self):
        if self.step._busy:
            return
        if self.step.inputs_changed():
            self.close()
            self.app.toast("素材或日期已变更，请重新生成排期")
            return
        plan = [p.copy() for p in self.plan]
        prefs = {}
        kws = []
        for p in plan:
            rid = p.get("recordId", "")
            if not rid:
                continue
            prefs[rid] = {"tmall": bool(p["_tmall"]), "douyin": bool(p["_douyin"])}
            cur = (p.get("关键词") or "").strip()
            if p["_kw"] != cur:
                kws.append((rid, p["_kw"]))
            p["douyin"] = bool(p["_douyin"])
            p["tmall"] = bool(p["_tmall"])
            p["关键词"] = p["_kw"]
        ai_pairs = [(p.get("recordId", ""),
                     {"tmall": bool(p.get("_ai_t")), "douyin": bool(p.get("_ai_d"))})
                     for p in plan if p.get("recordId", "")]
        payload = self.step._pv_payload
        items = payload[3] if payload and len(payload) > 3 else self.step.import_step.items
        self.step._set_busy("写入中…", writing=True)
        self.app.status(f"正在后台写入 {len(plan)} 条排期…")
        self.close()
        self.step.import_step._write_plan(plan, prefs, kws, ai_pairs=ai_pairs, scanned_items=items)


# 兼容旧引用：原来写在面板里的写入流程，挪到 ImportStep
def _noop():
    return None


def _paint_kw(cv, text: str) -> None:
    """活动关键词小框（28 高、圆角 8、右侧 ▾）。"""
    cv.delete("all")
    T.round_rect(cv, 0, 0, 159, 27, 8, fill=T.CARD, outline=T.LINE)
    label = text or "—"
    fnt = T.f(11.5)
    while T.text_w(label, fnt) > 128 and len(label) > 1:
        label = label[:-1]
    cv.create_text(8, 14, text=label, anchor="w", fill=T.T2, font=fnt)
    cv.create_text(149, 14, text="▾", anchor="w", fill=T.T4, font=T.f(10))
