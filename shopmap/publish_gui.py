# -*- coding: utf-8 -*-
"""第 6 步 · 核对发布内容；第 7 步 · 发布执行（共用一套 9 列清单与勾选状态）。"""
from __future__ import annotations

import contextlib
import io
import queue
import subprocess
import time
import tkinter as tk
from tkinter import ttk

from . import batchlog
from . import diag
from . import dws_client
from . import env_check
from . import theme as T
from . import thumbs
from . import ui_mode as ui
from .publish import executor as ex
from .publish import platpref
from .publish import recheck
from .publish import rowstore
from .publish.platforms import PLATFORM_ORDER
from .retry_monitor import (
    BACKOFF_DELAYS,
    MonitorHandle,
    MonitorHub,
    MonitorSnapshot,
    MonitorStopped,
    PendingWritebackStore,
    WritebackStoreError,
    _row_matches_cells,
    get_hub,
)
from .settings import DISABLED_PLATFORMS
from .lifecycle import WorkStopped, checkpoint, stopping

_MONITOR_BUSY_MSG = "当前有自动监控任务正在运行，请等待完成或先点击顶部「停止监控」后再操作。"

PLAT_LABEL = {"tmall": "光合", "douyin": "抖音", "xiaohongshu": "小红书"}
PLAT_SEL = [k for k in PLATFORM_ORDER if k not in DISABLED_PLATFORMS]


def _split_published(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """按「作品id」把行分成未发布 / 已发布。

    任一平台有作品id 就当这行已经发过，不再读进清单（用户要求：
    之前已发布过的行不要读取）。列不存在时按未发布处理，不误删。
    """
    keep, done = [], []
    for r in rows:
        (done if ex.dws.published_work_id(r) else keep).append(r)
    return keep, done


class _Tee(io.TextIOBase):
    def __init__(self, q: "queue.Queue"):
        self.q = q

    def write(self, s: str) -> int:
        for line in s.splitlines():
            if line.strip():
                self.q.put(("log", line))
        return len(s)

    def flush(self) -> None:
        pass


class ResShim:
    """结果表的 Treeview 兼容层（--gui-run 会读它）。"""

    def __init__(self) -> None:
        self.order: list[str] = []
        self.vals: dict[str, tuple] = {}
        self._key_to_iid: dict[object, str] = {}

    def add(self, values: tuple) -> str:
        iid = f"r{len(self.order) + 1}"
        self.order.append(iid)
        self.vals[iid] = values
        return iid

    def upsert(self, key: object, values: tuple) -> str:
        iid = self._key_to_iid.get(key)
        if iid and iid in self.vals:
            self.vals[iid] = values
            return iid
        iid = self.add(values)
        self._key_to_iid[key] = iid
        return iid

    def clear(self) -> None:
        self.order, self.vals = [], {}
        self._key_to_iid.clear()

    def get_children(self, *a):
        return tuple(self.order)

    def item(self, iid, key=None, **kw):
        return self.vals.get(iid, ()) if key == "values" else {"values": self.vals.get(iid, ())}

    def delete(self, *iids):
        for i in iids:
            if i in self.order:
                self.order.remove(i)
                self.vals.pop(i, None)


class PublishPanel:
    _THUMB_CACHE_MAX = 200
    COLS = [("发", 34), ("排序", 38), ("图", 46), ("款号", 84), ("标题 / 正文", 0),
            ("光合", 86), ("抖音", 86), ("定时", 76), ("校验", 168)]

    def __init__(self, app, *, monitor_hub: MonitorHub | None = None) -> None:
        self.app = app
        self.monitor_hub: MonitorHub = (
            monitor_hub
            if monitor_hub is not None
            else (getattr(app, "monitor_hub", None) or get_hub())
        )
        self._monitor_handle: MonitorHandle | None = None
        self._retry_backoff_delays: tuple[float, ...] | None = None
        self._writeback_store: PendingWritebackStore | None = None
        self.rows: list[dict] = []
        self.by_rid: dict[str, dict] = {}
        self.plans: dict[str, dict] = {}
        self.checked: dict[str, bool] = {}
        self.plat_on: dict[str, dict] = {}
        self._thumbs: dict[str, tk.PhotoImage] = {}
        self._row_kh: dict[str, str] = {}
        self._ui: dict[str, dict] = {}
        self._wrap = 420
        self.day_var = tk.StringVar(value="本批全部")
        self._day_boxes = []
        self._day_map = {}
        self._day_rows = []
        self._view_job = None
        self._cover_paths = {}
        self.needs_reload = False
        self.q: "queue.Queue[tuple]" = queue.Queue()
        self.running = False
        self._loading = False
        self._step = 6
        self._dry_default = False

        self.dry_var = tk.BooleanVar(value=False)
        self.writeback_var = tk.BooleanVar(value=True)
        # 默认只看本批刚写入的行；勾上才列出所有未发布的历史行
        self.all_rows_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="就绪")
        self.plat_vars = {k: tk.BooleanVar(value=bool(app.plat.get(k, True)))
                          for k in PLAT_SEL}
        self.rtree = ResShim()

        self._build6()
        self._build7()
        self._poll()

    # ================= 第 6 步 =================
    def _build6(self) -> None:
        self.card6 = T.Card(self.app.stage, pad=0, shadow=False)
        head, act = T.panel_head(
            self.card6.body, "第 6 步", "核对发布内容",
            "点「发」列选中该行；点平台胶囊切换该行发到哪些平台")
        self.btn_reload6 = T.Btn(act, "↻ 读取主表待发布行", self._load_rows)
        self.btn_reload6.pack(side="left", padx=(0, 8))
        T.Btn(act, "全选行", lambda: self._set_all_rows(True)).pack(side="left", padx=(0, 8))
        T.Btn(act, "全不选", lambda: self._set_all_rows(False)).pack(side="left", padx=(0, 8))
        self.btn_to = T.Btn(act, "去发布 →", self._to_publish, kind="primary")
        self.btn_to.pack(side="left")

        bar = self._toolbar(self.card6.body, warning=False)
        tk.Frame(self.card6.body, bg=T.LINE2, height=1).pack(fill="x")
        self.list6 = self._list_area(self.card6.body)

    # ================= 第 7 步 =================
    def _build7(self) -> None:
        self.card7 = T.Card(self.app.stage, pad=0, shadow=False)
        head, act = T.panel_head(
            self.card7.body, "第 7 步", "发布执行",
            "点「发」列选中该行，点平台列切换这一行发到哪些平台；不勾演练 = 真发布")
        self.btn_reload7 = T.Btn(act, "↻ 读取主表待发布行", self._load_rows)
        self.btn_reload7.pack(side="left", padx=(0, 8))
        T.Btn(act, "全选行", lambda: self._set_all_rows(True)).pack(side="left", padx=(0, 8))
        T.Btn(act, "全不选", lambda: self._set_all_rows(False)).pack(side="left", padx=(0, 8))
        self.btn_stop_monitor = T.Btn(act, "停止监控", self._stop_monitor, kind="default")
        self.btn_stop_monitor.pack(side="left", padx=(0, 8))
        self.btn_stop_monitor.state(["disabled"])
        self.btn_run = T.Btn(act, "发布选中的 →", self._start, kind="accent")
        self.btn_run.pack(side="left")
        self._reload_btns = [self.btn_reload6, self.btn_reload7]

        bar = self._toolbar(self.card7.body, warning=True)
        tk.Frame(self.card7.body, bg=T.LINE2, height=1).pack(fill="x")

        # 下方：执行结果 + 运行日志
        bottom = tk.Frame(self.card7.body, bg=T.CARD, height=190)
        bottom.pack(side="bottom", fill="x", padx=14, pady=(8, 10))
        bottom.pack_propagate(False)
        bottom.grid_propagate(False)
        self.bottom = bottom
        bottom.grid_columnconfigure(0, weight=115, uniform="b")
        bottom.grid_columnconfigure(1, weight=100, uniform="b")
        bottom.grid_rowconfigure(0, weight=1)

        res = T.Card(bottom, shadow=False, radius=12)
        res.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        rb = tk.Frame(res.body, bg=T.CARD)
        rb.pack(fill="both", expand=True)
        rh = tk.Frame(rb, bg=T.CARD)
        rh.pack(fill="x", padx=14, pady=(11, 8))
        tk.Label(rh, text="执行结果", bg=T.CARD, fg=T.TEXT, font=T.f(13.5, "bold")
                 ).pack(side="left")
        self.res_hint = tk.Label(rh, text="还没有执行", bg=T.CARD, fg=T.T4, font=T.f(11.5))
        self.res_hint.pack(side="left", padx=(10, 0))
        self.res_table = _ResTable(rb, self)

        logc = T.Card(bottom, shadow=False, radius=12)
        logc.grid(row=0, column=1, sticky="nsew")
        lb = tk.Frame(logc.body, bg=T.CARD)
        lb.pack(fill="both", expand=True)
        lh = tk.Frame(lb, bg=T.CARD)
        lh.pack(fill="x", padx=14, pady=(11, 6))
        tk.Label(lh, text="运行日志", bg=T.CARD, fg=T.TEXT, font=T.f(13.5, "bold")
                 ).pack(side="left")
        self.log_state = tk.Label(lh, text="就绪", bg=T.CARD, fg=T.T4, font=T.f(11.5))
        self.log_state.pack(side="right")
        self.pbar = tk.Canvas(lb, height=4, bg=T.CARD, highlightthickness=0, bd=0)
        self.pbar.pack(fill="x", padx=12 - 0, pady=(0, 6))
        self.pbar.bind("<Configure>", lambda e: self._draw_pbar())
        self._pct = 0
        self.log = T.LogBox(lb, h=120, bg_fill=T.CARD)
        self.log.pack(fill="both", expand=True, padx=0, pady=0)
        # 清单放在结果区之后 pack：pack 先照顾非 expand 的底部两块，剩下的才给清单
        self.list7 = self._list_area(self.card7.body, weight=15)

    def _draw_pbar(self):
        self.pbar.delete("all")
        w = self.pbar.winfo_width()
        if w < 4:
            return
        T.round_rect(self.pbar, 0, 0, w, 4, 2, fill="#EEF0F6", outline="")
        if self._pct:
            T.round_rect(self.pbar, 0, 0, max(3, w * self._pct / 100), 4, 2,
                         fill=T.PRIMARY, outline="")

    def _set_pct(self, pct: int):
        self._pct = max(0, min(100, int(pct)))
        self._draw_pbar()

    def _toolbar(self, master, *, warning: bool) -> tk.Frame:
        bar = tk.Frame(master, bg="#FCFCFE", height=48)
        bar.pack(fill="x")
        bar.pack_propagate(False)
        total_chip = T.Chip(bar, "共 0 行 · 显示前 0", kind="plain")
        total_chip.pack(side="left", padx=(14, 0))
        sel_chip = T.Chip(bar, "已选 0 行", kind="plain")
        sel_chip.pack(side="left", padx=(6, 0))
        ready_chip = T.Chip(bar, "能发 0 行", kind="plain")
        ready_chip.pack(side="left", padx=(6, 0))
        if not hasattr(self, "_chip_sets"):
            self._chip_sets = []
        self._chip_sets.append((total_chip, sel_chip, ready_chip))
        tk.Frame(bar, bg="#FCFCFE", width=8).pack(side="left")
        tk.Label(bar, text="平台：", bg="#FCFCFE", fg=T.T4, font=T.f(11.5)
                 ).pack(side="left", padx=(0, 6))
        bulk = {}
        for k in PLAT_SEL:
            c = T.Chip(bar, PLAT_LABEL[k], kind="on" if self.app.plat.get(k) else "plain",
                       h=26, fs=11.5, dot=True, bg="#FCFCFE",
                       command=lambda kk=k: self._bulk_plat(kk))
            c.pack(side="left", padx=(0, 6))
            bulk[k] = c
        if not hasattr(self, "_bulk_sets"):
            self._bulk_sets = []
        self._bulk_sets.append(bulk)
        self.bulk = bulk
        if warning:
            tk.Frame(bar, bg="#FCFCFE", width=12).pack(side="left")
            self.chk_all = T.Check(bar, "列出全部未发布行（含历史批次）",
                                   value=self.all_rows_var.get(), bg="#FCFCFE",
                                   command=self._toggle_scope)
            self.chk_all.pack(side="left")
            self.sw = T.Switch(bar, "演练模式（不真发）", value=False, bg="#FCFCFE",
                               command=self._set_dry)
            self.sw.pack(side="left")
            self.dry_var.trace_add("write", lambda *_: self.sw.set(bool(self.dry_var.get())))
            self.chk_wb = T.Check(bar, "写回表格状态", value=True, bg="#FCFCFE",
                                  command=self.writeback_var.set)
            self.chk_wb.pack(side="left", padx=(12, 0))
            self.writeback_var.trace_add("write", lambda *_: self.chk_wb.set(bool(self.writeback_var.get())))
            tk.Label(bar, text="⚠ 不勾「演练模式」= 真发布（发布前需先在首页确认环境）。"
                               "小红书已改手动，本程序不发小红书。",
                     bg="#FCFCFE", fg=T.RED, font=T.f(11.5)).pack(side="right", padx=(0, 14))
        else:
            tk.Label(bar, text="「校验」列写的就是还差什么", bg="#FCFCFE", fg=T.T4,
                     font=T.f(11.5)).pack(side="right", padx=(0, 14))
        return bar

    def _list_area(self, master, weight: int = 0) -> tk.Frame:
        box = tk.Frame(master, bg=T.CARD)
        if weight:
            box.pack(fill="both", expand=True)
        else:
            box.pack(fill="both", expand=True)
        days = ttk.Combobox(box, textvariable=self.day_var, state="readonly", width=22)
        days.pack(anchor="w", padx=14)
        days.bind("<<ComboboxSelected>>", lambda _: self._display_day())
        self._day_boxes.append(days)
        head = T.ListHead(box, [(t, w) for t, w in self.COLS], h=32)
        head.pack(fill="x", padx=(14, 23), pady=(1, 0))
        rows = T.VScroll(box, bg=T.CARD)
        rows.canvas.configure(yscrollcommand=self._queue_view)
        rows.pack(fill="both", expand=True, padx=14, pady=(16, 8))
        tk.Label(rows.inner, text="还没有读取", bg=T.CARD, fg=T.T2, font=T.f(13, "bold")
                 ).pack(pady=(44, 4))
        tk.Label(rows.inner, text="点上面的【↻ 读取主表待发布行】从钉钉主表拉最新行",
                 bg=T.CARD, fg=T.T4, font=T.f(12.5)).pack()
        box._head = head
        box._rows = rows
        return box

    # ---------- 数据 ----------
    def _load_rows(self) -> None:
        if self.running or self._loading:
            return
        self._loading = True
        self.running = True          # --gui-run 的 pump 靠这个判断读表结束
        self.q.put(("log", "正在读分发主表…"))
        self.app.status("读取分发主表…")
        on_done = getattr(self, "on_rows_loaded", None)

        # Tk 变量只能在主线程读，这里先取快照再交给后台
        fresh_ids = set(batchlog.ids())
        # 没有批次记录（还没写过表）时不强行收窄，否则界面会空着
        only_batch = (not bool(self.all_rows_var.get())) and bool(fresh_ids)

        def work():
            try:
                raw = ex.dws.read_rows()
                withvid = [r for r in raw if ex.dws.row_value(r, "视频路径").strip()]
                usable, published = _split_published(withvid)
                notbatch = 0
                if only_batch and fresh_ids:
                    keep = [r for r in usable if r.get("recordId", "") in fresh_ids]
                    notbatch = len(usable) - len(keep)
                    usable = keep
                self.q.put(("scope", (len(raw), len(usable), len(published), notbatch,
                                      only_batch)))
                plans: dict[str, dict] = {}
                total = max(1, len(usable))
                for idx, r in enumerate(usable, 1):
                    checkpoint()
                    rid = r.get("recordId", "")
                    per = {}
                    for key in PLATFORM_ORDER:
                        try:
                            per[key] = ex.plan_for(r, key, ignore_status=True)
                        except Exception as exc:  # noqa: BLE001
                            per[key] = {"action": "skip", "reason": f"校验异常：{exc}"}
                    plans[rid] = per
                    if idx % 4 == 0 or idx == total:
                        self.q.put(("status", (f"校验第 {idx}/{total} 行…",
                                               int(idx * 100 / total))))
                payload = (raw, usable, plans, None, published)
            except BaseException as exc:  # noqa: BLE001
                from .lifecycle import WorkStopped
                if isinstance(exc, WorkStopped):
                    if not self.app.workers.stop.is_set():
                        msg = "后台任务已中断，部分操作结果待核对（请勿盲目重复提交）"
                        self.q.put(("rows", ((None, None, None, RuntimeError(msg), []), None)))
                    raise
                if not isinstance(exc, Exception):
                    raise
                payload = (None, None, None, exc, [])
            self.q.put(("rows", (payload, on_done)))

        thread = self.app.workers.start(work, name="读取待发布记录")
        if thread is None:
            self._loading = False
            self.running = False
            self.app.status_done("读表未启动")

    def _cancel_view_job(self) -> None:
        job = getattr(self, "_view_job", None)
        self._view_job = None
        if job is not None and T._alive(getattr(self, "app", None)):
            try:
                self.app.after_cancel(job)
            except Exception:
                pass

    def _apply_rows(self, payload) -> None:
        raw, usable, plans, err, published = payload
        self._loading = False
        self.running = False
        if not T._alive(getattr(self, "app", None)):
            return
        if err is not None:
            self.app.status_done("读表失败")
            self.q.put(("log", f"读表失败：{err}"))
            ui.error(self, "读表失败", diag.body(err, "读表失败"))
            return
        if not (T._alive(getattr(self.list6, "_rows", None)) and T._alive(getattr(self.list7, "_rows", None))):
            return
        self._cancel_view_job()
        self.rows = usable
        self.needs_reload = False
        self._day_map = batchlog.day_labels()
        choices = list(dict.fromkeys(self._day_map.values())) or ["本批全部"]
        if self._day_map and any(r["recordId"] not in self._day_map for r in usable):
            choices.append("历史批次")
        for box in self._day_boxes:
            box.configure(values=choices)
        if self.day_var.get() not in choices:
            self.day_var.set(choices[0])
        self.by_rid = {r.get("recordId", ""): r for r in usable}
        self.checked = {}
        self.plat_on = {}
        self._row_kh = {}
        prefs = platpref.load()
        for box in (self.list6, self.list7):
            for w in box._rows.inner.winfo_children():
                w.destroy()
        self._ui = {}
        for idx, r in enumerate(usable):
            rid = r.get("recordId", "")
            per = plans.get(rid, {})
            self.plans[rid] = per
            pref = prefs.get(rid) or {}
            self.plat_on[rid] = {k: bool(self.app.plat.get(k, True))
                                 and (per.get(k, {}).get("action") == "run")
                                 and bool(pref.get(k, True)) for k in PLAT_SEL}
            self.checked[rid] = bool(self._day_map.get(rid) and any(self.plat_on[rid].values()))
        self.q.put(("log", f"主表共 {len(raw)} 行；已发布 {len(published)} 行不读取，"
                           f"列出 {len(usable)} 行"))
        self.q.put(("log", "勾选要发的行（点「发」列方格），再点【发布选中的】"))
        self.app.status_done(f"读到 {len(usable)} 行")
        self.list6._rows.reset()
        self.list7._rows.reset()
        self._display_day()

    def _display_day(self):
        self._cancel_view_job()
        if not T._alive(getattr(self, "app", None)):
            return
        view = self._active_rows()
        if not (T._alive(view) and T._alive(getattr(view, "inner", None))):
            return
        for box in (self.list6, self.list7):
            rows_box = getattr(box, "_rows", None)
            if T._alive(rows_box) and T._alive(getattr(rows_box, "inner", None)):
                for w in rows_box.inner.winfo_children():
                    w.destroy()
        self._ui.clear()
        self._row_kh.clear()
        day = self.day_var.get()
        other = "历史批次" if self._day_map else "本批全部"
        self._day_rows = [row for row in self.rows if self._day_map.get(row["recordId"], other) == day]
        self._row_kh = {row["recordId"]:ex.kuanhao_of(row) or "" for row in self._day_rows}
        self._trim_thumbs()
        view.inner.configure(height=max(1,len(self._day_rows)*_PubRow.H))
        view.reset()
        self._draw_view()
        self._update_count()
        self._prefetch_thumbs()

    def _active_rows(self) -> tk.Frame:
        return self.list7._rows if self._step == 7 else self.list6._rows

    def _queue_view(self, *_):
        if not T._alive(getattr(self, "app", None)):
            return
        if self._view_job is None:
            try:
                self._view_job = self.app.after_idle(self._draw_view_idle)
            except (tk.TclError, RuntimeError):
                self._view_job = None

    def _draw_view_idle(self):
        self._view_job = None
        self._draw_view()

    def _draw_view(self):
        if not T._alive(getattr(self, "app", None)):
            return
        view = self._active_rows()
        cv = getattr(view, "canvas", None)
        if not (T._alive(view) and T._alive(cv)):
            return
        try:
            start = max(0,int(cv.canvasy(0))//_PubRow.H-1)
            stop = min(len(self._day_rows),int(cv.canvasy(cv.winfo_height()))//_PubRow.H+2)
            visible = {r["recordId"] for r in self._day_rows[start:stop]}
            for rid in self._ui.keys()-visible:
                for widget in self._ui.pop(rid)["rows"]:
                    widget.destroy()
            for idx in range(start,stop):
                row = self._day_rows[idx]
                if row["recordId"] not in self._ui:
                    self._add_row(row,idx)
        except (tk.TclError, RuntimeError):
            return

    def _prefetch_thumbs(self) -> None:
        kuanhaos = sorted({kh for kh in self._row_kh.values() if kh and kh not in self._cover_paths})
        if not kuanhaos:
            return
        videos = {}
        for rid, kh in self._row_kh.items():
            ukh = (kh or "").strip().upper()
            if ukh and ukh not in videos:
                row = self.by_rid.get(rid)
                vp = ex.dws.row_value(row, "视频路径") if row else ""
                if vp:
                    videos[ukh] = vp

        def work():
            try:
                m = thumbs.prepare_cover(kuanhaos, 42, 42, videos=videos)
                self.q.put(("thumbs", {k: str(thumbs.rounded(v,42,42,8) or v)
                                       for k,v in m.items() if v}))
            except Exception:
                pass

        self.app.workers.start(work, name="准备发布预览图")

    def _apply_thumbs(self, mapping: dict) -> None:
        self._cover_paths.update(mapping)
        for rid, ui_ in self._ui.items():
            img = self._thumbnail(self._row_kh[rid])
            for row in ui_["rows"]:
                if img is not row._thumb:
                    row._thumb = img
                    row.redraw()

    def _trim_thumbs(self, *, max_size: int | None = None) -> None:
        limit = self._THUMB_CACHE_MAX if max_size is None else max(0, int(max_size))
        if len(self._thumbs) <= limit:
            return
        keep = {kh for kh in self._row_kh.values() if kh}
        for key in list(self._thumbs):
            if key not in keep:
                self._thumbs.pop(key, None)
        while len(self._thumbs) > limit:
            oldest = next(iter(self._thumbs))
            self._thumbs.pop(oldest, None)

    def _thumbnail(self, kh):
        if kh not in self._thumbs and kh in self._cover_paths:
            if len(self._thumbs) >= self._THUMB_CACHE_MAX:
                self._trim_thumbs(max_size=self._THUMB_CACHE_MAX - 1)
            try:
                self._thumbs[kh] = tk.PhotoImage(file=self._cover_paths[kh])
            except tk.TclError:
                self._cover_paths.pop(kh, None)
        return self._thumbs.get(kh)

    def _add_row(self, r: dict, idx: int) -> str:
        rid = r.get("recordId", "")
        row = _PubRow(self._active_rows().inner, self, rid, r, idx)
        row._thumb = self._thumbnail(self._row_kh[rid])
        row.place(x=0,y=idx*_PubRow.H,relwidth=1,height=_PubRow.H)
        self._ui[rid] = {"rows": [row]}
        return rid

    # ---------- 勾选 / 平台 ----------
    def toggle_sel(self, rid: str) -> None:
        self.checked[rid] = not self.checked.get(rid, False)
        self._refresh_row(rid)

    def toggle_plat(self, rid: str, key: str) -> None:
        can = (self.plans.get(rid, {}).get(key) or {}).get("action") == "run"
        if not can:
            why = (self.plans.get(rid, {}).get(key) or {}).get("reason") or "不可发"
            self.app.toast("这个平台发不了：" + why[:40])
            return
        cur = self.plat_on.setdefault(rid, {})
        cur[key] = not bool(cur.get(key))
        self._refresh_row(rid)

    def _set_all_rows(self, v: bool) -> None:
        for r in self.rows:
            rid = r.get("recordId", "")
            self.checked[rid] = bool(v)
            self._refresh_row(rid, recount=False)
        self._update_count()

    def _bulk_plat(self, key: str) -> None:
        """顶部平台胶囊：整列开/关。打开时清掉行级关闭（能发的行全部亮起）。"""
        on = not bool(self.app.plat.get(key, True))
        self.app.plat[key] = on
        for r in self.rows:
            rid = r.get("recordId", "")
            can = (self.plans.get(rid, {}).get(key) or {}).get("action") == "run"
            self.plat_on.setdefault(rid, {})[key] = bool(on and can)
        self.sync_bulk()
        for rid in list(self._ui):
            self._refresh_row(rid)
        self.app.refresh_chips()

    def sync_bulk(self) -> None:
        for bulk in getattr(self, "_bulk_sets", []):
            for k, c in bulk.items():
                c.set(PLAT_LABEL[k], "on" if self.app.plat.get(k) else "plain")
        for k, v in getattr(self, "plat_vars", {}).items():
            try:
                v.set(bool(self.app.plat.get(k)))
            except Exception:
                pass

    def reload_prefs(self) -> None:
        prefs = platpref.load()
        for rid in list(self.plat_on):
            pref = prefs.get(rid) or {}
            before = self.plat_on[rid].copy()
            for k in PLAT_SEL:
                can = (self.plans.get(rid, {}).get(k) or {}).get("action") == "run"
                self.plat_on[rid][k] = bool(self.app.plat.get(k, True)) and can \
                    and bool(pref.get(k, True))
            if self.plat_on[rid] != before:
                self._refresh_row(rid, recount=False)
        self._update_count()

    @staticmethod
    def _short_why(platform: str, reason: str) -> str:
        r = reason or ""
        if platform == "douyin":
            try:
                from .publish.batch import douyin_tag
                return douyin_tag(r)
            except Exception:
                pass
        if "作品id" in r:
            return "已发过"
        if "商品货号" in r:
            return "缺款号"
        if "商品对照表" in r:
            return "缺商品主数据"
        if "视频" in r:
            return "缺视频"
        return "不可"

    def _refresh_row(self, rid: str, *, recount: bool = True) -> None:
        ui_ = self._ui.get(rid)
        if not ui_:
            return
        for key in PLAT_SEL:
            can = (self.plans.get(rid, {}).get(key) or {}).get("action") == "run"
            on = bool(self.plat_on.get(rid, {}).get(key))
            if not can or not self.app.plat.get(key, True):
                on = False
                self.plat_on.setdefault(rid, {})[key] = False
        for row in ui_.get("rows", []):
            row.redraw()
        if recount:
            self._update_count()

    def _update_count(self) -> None:
        sel = [r for r in self.rows if self.checked.get(r.get("recordId", ""))]
        ready = 0
        for r in sel:
            rid = r.get("recordId", "")
            if any(self.plat_on.get(rid, {}).get(k) for k in PLAT_SEL):
                ready += 1
        total = len(self.rows)
        for tc, sc, rc in getattr(self, "_chip_sets", []):
            tc.set(f"共 {total} 行 · 当前显示 {len(self._day_rows)}", "plain")
            sc.set(f"已选 {len(sel)} 行", "plain")
            rc.set(f"能发 {ready} 行", "plain")
        if self._step == 6:
            self.app.foot.set(f"已选 {len(sel)} 行，其中 {ready} 行可以发布" if sel else "就绪",
                              0)

    def plat_label(self, rid: str, key: str) -> tuple[bool, bool, str]:
        """(能发, 亮着, 原因)"""
        per = self.plans.get(rid, {}).get(key) or {}
        can = per.get("action") == "run"
        on = can and bool(self.app.plat.get(key, True)) and bool(
            self.plat_on.get(rid, {}).get(key))
        why = self._short_why(key, per.get("reason") or "")
        return can, on, why

    def plats_of(self, rid: str) -> list[str]:
        return [PLAT_LABEL[k] for k in PLAT_SEL
                if self.plat_on.get(rid, {}).get(k) and self.app.plat.get(k, True)]

    # ---------- 步骤切换 ----------
    def on_show(self, n: int) -> None:
        changed = self._step != n
        self._step = n
        self._update_count()
        if self.needs_reload:
            self._load_rows()
        elif changed and self.rows:
            self._display_day()

    def _to_publish(self) -> None:
        ready = [r for r in self.rows
                 if self.checked.get(r.get("recordId", ""))
                 and self.plats_of(r.get("recordId", ""))]
        if not ready:
            self.app.toast("先点行首「发」方格勾选，且至少要有一个平台能发")
            return
        self.app.after_step(6, 7)
        self.app.toast(f"已带入 {len(ready)} 行，接下来点【发布选中的 →】")

    def _set_dry(self, on: bool) -> None:
        self.dry_var.set(bool(on))

    def _toggle_scope(self, on: bool) -> None:
        """切换读表范围后立刻重读一次，免得界面还停在旧范围。"""
        self.all_rows_var.set(bool(on))
        if self.rows:
            self._load_rows()

    # ---------- 执行 ----------
    def _start(self) -> None:
        if self.running or self.needs_reload:
            return
        if not ui.is_headless() and not env_check.is_confirmed():
            ui.warn(self, "先在第 1 步确认环境",
                    "发布前请在第 1 步点【环境没问题，下一步 →】：\n"
                    "抖店 / 光合任一登录态失效，整批都会失败（尤其光合 cookie 只活几天）。")
            self.app.goto(1)
            return
        env_check.clear_confirm()
        self.q.put(("log", "环境已确认，开始按勾选执行。下一个批次发布前需要重新确认一次。"))
        picked = []
        for r in self.rows:
            rid = r.get("recordId", "")
            if not self.checked.get(rid):
                continue
            plats = [k for k in PLAT_SEL if self.plat_on.get(rid, {}).get(k)]
            if plats:
                picked.append((rid, plats))
        if not picked:
            ui.warn(self, "没选", "请先勾选要发布的行，并确认平台")
            return

        dry = bool(self.dry_var.get())
        commit = bool(self.writeback_var.get())
        summary = [f"共 {len(picked)} 行；" + ("演练模式（不真发）" if dry else "★ 真发布 ★")]
        for rid, plats in picked:
            row = self.by_rid[rid]
            title = ex.dws.row_value(row, "标题")
            kh = ex.kuanhao_of(row) or "-"
            for k in plats:
                p = self.plans[rid].get(k, {})
                if p.get("action") != "run":
                    summary.append(f"  {kh} / {PLAT_LABEL[k]}：不会发 —— {p.get('reason')}")
                else:
                    summary.append(f"  {kh} / {PLAT_LABEL[k]}：标题《{title[:24]}》"
                                   f" 商品ID={p.get('商品ID') or '（不挂商品）'}")
        self.q.put(("log", "=== 发布汇总 ==="))
        for line in summary:
            self.q.put(("log", line))

        if not dry and not ui.is_headless():
            self._confirm(picked, commit, summary, dry)
            return
        self._go(picked, dry, commit)

    def _confirm(self, picked, commit: bool, summary: list[str], dry: bool) -> None:
        m = T.Modal(self.app, 560, min(600, 250 + 44 * max(1, min(len(picked), 6))), title="确认真发布")
        body = tk.Frame(m.body, bg=T.CARD)
        body.pack(fill="both", expand=True, padx=18, pady=14)
        for rid, plats in picked[:8]:
            row = self.by_rid[rid]
            kh = ex.kuanhao_of(row) or "-"
            line = tk.Frame(body, bg=T.CARD)
            line.pack(fill="x", pady=6)
            tk.Label(line, text=f"{kh} · 排序 {ex.dws.row_value(row, '排序')}",
                     bg=T.CARD, fg=T.T3, font=T.f(12.5), anchor="w").pack(side="left")
            tk.Label(line, text=" / ".join(PLAT_LABEL[k] for k in plats), bg=T.CARD,
                     fg=T.TEXT, font=T.f(12.5, "bold")).pack(side="right")
            tk.Frame(body, bg="#F0F1F6", height=1).pack(fill="x")
        note = tk.Frame(body, bg=T.WARN_SOFT)
        note.pack(fill="x", pady=(12, 0))
        tk.Label(note, text="不是演练：会真的提交到光合 / 抖音，抖店挂车额度扣减后不返还。",
                 bg=T.WARN_SOFT, fg=T.WARN, font=T.f(12), justify="left", anchor="w",
                 wraplength=500).pack(fill="x", padx=12, pady=10)
        foot = tk.Frame(m.body, bg="#FCFCFE")
        foot.pack(fill="x", side="bottom")
        tk.Frame(foot, bg=T.LINE2, height=1).pack(fill="x")
        inner = tk.Frame(foot, bg="#FCFCFE")
        inner.pack(fill="x", padx=18, pady=12)
        T.Btn(inner, "确认发布", lambda: (m.close(), self._go(picked, dry, commit)),
              kind="primary").pack(side="right")
        T.Btn(inner, "取消", m.close).pack(side="right", padx=(0, 8))
        m.show()

    def _get_monitor_hub(self) -> MonitorHub:
        hub = getattr(self, "monitor_hub", None)
        if hub is not None:
            return hub
        app = getattr(self, "app", None)
        return getattr(app, "monitor_hub", None) or get_hub()

    def _set_reload_enabled(self, enabled: bool) -> None:
        spec = ["!disabled"] if enabled else ["disabled"]
        for btn in getattr(self, "_reload_btns", ()):
            try:
                btn.state(spec)
            except Exception:
                pass

    def _set_stop_monitor_enabled(self, enabled: bool) -> None:
        btn = getattr(self, "btn_stop_monitor", None)
        if btn is not None:
            try:
                btn.state(["!disabled"] if enabled else ["disabled"])
            except Exception:
                pass

    def _release_run_ui(self, *, allow_run: bool = True) -> None:
        self.running = False
        self._monitor_handle = None
        if allow_run:
            try:
                self.btn_run.state(["!disabled"])
            except Exception:
                pass
            self._set_reload_enabled(True)
        self._set_stop_monitor_enabled(False)

    def _stop_monitor(self) -> None:
        handle = getattr(self, "_monitor_handle", None)
        if handle is None:
            return
        handle.request_stop()
        self._set_stop_monitor_enabled(False)
        try:
            self.log_state.configure(text="正在停止监控…")
        except Exception:
            pass
        if hasattr(self, "q") and self.q is not None:
            self.q.put(("log", "用户点击「停止监控」，正在安全收尾（不会中断程序其他功能）…"))

    def _go(self, picked, dry: bool, commit: bool) -> None:
        if self.app.workers.stop.is_set():
            return
        hub = self._get_monitor_hub()
        delays = tuple(getattr(self, "_retry_backoff_delays", None) or BACKOFF_DELAYS)
        total_items = sum(len(plats) for _rid, plats in picked)
        handle = hub.acquire_exclusive(
            "publish", "发布执行", total_count=total_items, backoff_delays=delays,
        )
        if handle is None:
            if hasattr(self, "q") and self.q is not None:
                self.q.put(("log", f"⚠ {_MONITOR_BUSY_MSG}"))
            ui.warn(self, "已有任务正在监控运行", _MONITOR_BUSY_MSG)
            return

        started = False
        try:
            from . import runlog
            runlog.start_batch("发布执行", {"条数": len(picked), "演练模式": dry, "写回表格": commit})
            self.res_table.clear()
            self.rtree.clear()
            self.res_hint.configure(text="0 行已执行")
            self.log_state.configure(text="执行中…")
            self._set_pct(0)
            self.running = True
            self.btn_run.state(["disabled"])
            self._set_reload_enabled(False)
            self._set_stop_monitor_enabled(True)
            self._monitor_handle = handle
            self.app.status("正在发布…", 0)
            thread = self.app.workers.start(
                self._worker, (picked, dry, commit, handle), name="发布与结果回写",
            )
            if thread is not None:
                started = True
        except Exception as exc:  # noqa: BLE001
            if hasattr(self, "q") and self.q is not None:
                self.q.put(("log", f"❌ 启动发布失败：{type(exc).__name__}: {exc}"))
            ui.error(self, "发布失败", diag.body(exc, "启动发布失败"))
        finally:
            if not started:
                finished_ok = False
                try:
                    hub.finish(
                        handle.task_id,
                        MonitorSnapshot(
                            task_id=handle.task_id,
                            kind="publish",
                            title="发布执行",
                            phase="stopped",
                            round_no=1,
                            reason="发布任务未启动（后台忙碌或程序正在退出）",
                            active=False,
                            can_retry_now=False,
                            can_stop=False,
                        ),
                    )
                    finished_ok = True
                except Exception:
                    finished_ok = False
                if not finished_ok:
                    try:
                        hub.finish(handle.task_id)
                    except Exception:
                        pass
                self._release_run_ui(allow_run=not self.app.workers.stop.is_set())
                try:
                    self.log_state.configure(text="未启动")
                except Exception:
                    pass
                self.app.status_done("发布未启动")

    def _worker(self, picked, dry: bool, commit: bool, handle: MonitorHandle | None = None) -> None:
        summary: dict | None = None
        worker_err: Exception | None = None
        user_stopped = False
        work_stopped_exc: BaseException | None = None
        try:
            tee = _Tee(self.q)
            summary = self._run_rows_monitored(picked, dry, commit, tee, handle=handle)
            user_stopped = bool((summary or {}).get("phase") == "stopped" and not stopping())
        except MonitorStopped:
            user_stopped = not stopping()
        except WorkStopped as exc:
            work_stopped_exc = exc
            raise
        except Exception as exc:  # noqa: BLE001
            worker_err = exc
            self.q.put(("log", f"❌ {type(exc).__name__}: {exc}"))
            self.q.put(("error", exc))
        finally:
            if handle is not None:
                try:
                    hub = self._get_monitor_hub()
                    if hub.get_handle(handle.task_id) is not None:
                        hub.finish(handle.task_id)
                except Exception:
                    pass
            if worker_err is not None:
                pass
            elif work_stopped_exc is not None or stopping():
                self.q.put(("stopped", len(picked)))
            elif user_stopped:
                self.q.put(("monitor_stopped", len(picked)))
            else:
                self.q.put(("done", summary if isinstance(summary, dict) else len(picked)))

    @staticmethod
    def _task_identity(row: dict, platform: str) -> tuple[str, str, str, str]:
        return (
            ex.dws.row_value(row, "视频路径").strip(),
            ex.account_for(row, platform),
            ex.dws.row_value(row, "标题").strip(),
            ex.dws._cmp_key(ex.dws.row_value(row, "定时发布")),
        )

    @staticmethod
    def _is_audit_rejected_cells(cells: dict | None, key: str, extra_text: str = "") -> bool:
        """统一判断某平台单元格（状态/失败说明）或补充文本是否属于审核未通过/驳回。"""
        plat = str(key or "").strip().lower()
        parts: list[str] = []
        if isinstance(cells, dict) and plat in ex.PLATFORMS:
            pf = ex.PLATFORMS[plat]
            for fid in (pf.get("status"), pf.get("fail")):
                if fid and fid in cells:
                    parts.append(dws_client.cell_to_text(cells.get(fid)).strip())
        if extra_text:
            parts.append(str(extra_text).strip())
        blob = " ".join(p for p in parts if p)
        if not blob:
            return False
        return any(
            w in blob
            for w in ("审核未通过", "审核不通过", "审核驳回", "公域审核不通过", "公域审核未通过", "驳回", "违规", "不通过", "未通过")
        )

    def _run_rows_monitored(
        self,
        picked,
        dry: bool,
        commit: bool,
        tee,
        *,
        handle: MonitorHandle | None = None,
        writeback_store: PendingWritebackStore | None = None,
    ) -> dict:
        """第 7 步自动监控重试闭环：损坏阻断、禁上传守门、补写严验、预写归属清理、重读防漂移、审核驳回精准展示、逐平台取消。"""
        hub = self._get_monitor_hub()
        workers = getattr(getattr(self, "app", None), "workers", None)
        global_stop = getattr(workers, "stop", None)
        delays = tuple(getattr(self, "_retry_backoff_delays", None) or BACKOFF_DELAYS)

        if handle is None:
            handle = getattr(self, "_monitor_handle", None)
        if handle is None:
            handle = hub.acquire_exclusive("publish", "发布执行", backoff_delays=delays)
            if handle is None:
                raise RuntimeError(_MONITOR_BUSY_MSG)
        elif hub.get_handle(handle.task_id) is None:
            hub.register(handle)

        # P1-09：拿到 handle 后立即进入最外层 try/finally，零无保护代码窗口
        round_no = 0
        final_phase = "done"
        final_reason = "发布完成"
        final_detail = ""
        total_tasks = 0
        done_tasks: set[tuple[str, str]] = set()
        terminal_tasks: set[tuple[str, str]] = set()
        audit_rejected_tasks: set[tuple[str, str]] = set()
        external_wb_audit_rejected: set[tuple[str, str]] = set()
        conflict_tasks: set[tuple[str, str]] = set()
        recheck_overflow_tasks: set[tuple[str, str]] = set()
        paused_login_accounts: dict[tuple[str, str], str] = {}
        paused_login_tasks: set[tuple[str, str]] = set()
        retry_publish: list[tuple[str, str]] = []
        pending_cleanup: dict[tuple[str, str], tuple[dict, str]] = {}
        readonly_recheck: dict[tuple[str, str], int] = {}
        non_retryable_wb: set[tuple[str, str]] = set()
        forbid_upload_keys: set[tuple[str, str]] = set()
        wb_store: PendingWritebackStore | None = None

        def _wb_retryable_count() -> int:
            if not commit or wb_store is None:
                return 0
            try:
                entries = wb_store.list_all()
            except WritebackStoreError:
                return 0
            return sum(
                1
                for e in entries
                if (e["record_id"], e["platform"]) not in non_retryable_wb
            )

        def _counts() -> tuple[int, int, int]:
            done_n = len(done_tasks)
            blocked_n = (
                len(terminal_tasks)
                + len(audit_rejected_tasks)
                + len(conflict_tasks)
                + len(recheck_overflow_tasks)
                + len(paused_login_tasks)
            )
            retry_n = (
                len(retry_publish)
                + len(pending_cleanup)
                + _wb_retryable_count()
                + len(readonly_recheck)
            )
            return done_n, retry_n, blocked_n

        def _emit_snap(
            phase: str,
            round_no_val: int,
            *,
            reason: str = "",
            detail: str = "",
            countdown_sec: int = 0,
            active: bool = True,
            can_retry_now: bool = False,
            can_stop: bool = True,
        ) -> MonitorSnapshot:
            done_n, retry_n, blocked_n = _counts()
            snap = MonitorSnapshot(
                task_id=handle.task_id,
                kind="publish",
                title="发布执行",
                phase=phase,
                round_no=max(1, round_no_val),
                done_count=done_n,
                total_count=total_tasks,
                retryable_count=retry_n,
                blocked_count=blocked_n,
                countdown_sec=max(0, int(countdown_sec)),
                reason=reason,
                detail=detail,
                active=active,
                can_retry_now=can_retry_now,
                can_stop=can_stop,
            )
            if active:
                hub.update(snap)
            else:
                hub.finish(handle.task_id, snap)
            return snap

        try:
            self._monitor_handle = handle
            wb_store = writeback_store or getattr(self, "_writeback_store", None) or PendingWritebackStore()
            mode = "dry-run" if dry else "publish"
            max_readonly_recheck = 3

            # 展开所有选中的 (rid, platform) 任务（保序去重），并固化启动时身份快照（P1-06）
            tasks: list[tuple[str, str]] = []
            seen_t: set[tuple[str, str]] = set()
            initial_identity: dict[tuple[str, str], tuple[str, str, str, str]] = {}
            for rid, plats in picked:
                row = self.by_rid.get(rid)
                if row is None:
                    continue
                for key in plats:
                    tk_item = (rid, key)
                    if tk_item not in seen_t:
                        seen_t.add(tk_item)
                        tasks.append(tk_item)
                        initial_identity[tk_item] = self._task_identity(row, key)

            task_set = set(tasks)
            total_tasks = len(tasks)
            retry_publish = list(tasks)

            def _is_stopped() -> bool:
                return handle.is_stopped(global_stop) or stopping()

            def _summary_text(round_no_val: int) -> str:
                ok_n = len(done_tasks)
                fail_or_rej = len(terminal_tasks) + len(audit_rejected_tasks) + len(conflict_tasks)
                pend_n = len(recheck_overflow_tasks)
                login_n = len(paused_login_tasks)
                ext_rej_n = len(external_wb_audit_rejected)
                blocked_n = fail_or_rej + pend_n + login_n
                if blocked_n == 0 and ext_rej_n == 0:
                    return (
                        f"经第 {round_no_val} 轮自动监控重试已全部完成（成功 {ok_n}）"
                        if round_no_val >= 2
                        else f"发布完成（成功 {ok_n}）"
                    )
                if blocked_n == 0 and ext_rej_n > 0:
                    return f"本批选中成功 {ok_n} 条，另含历史补写审核未通过 {ext_rej_n} 条，请核对"
                parts = [f"成功 {ok_n}", f"失败或驳回 {fail_or_rej}", f"待核对 {pend_n}"]
                if login_n:
                    parts.append(f"登录暂停 {login_n}")
                if ext_rej_n:
                    parts.append(f"另含历史补写审核未通过 {ext_rej_n} 条")
                return "本批结束：" + " / ".join(parts)

            def _emit_pct() -> None:
                done_n, _retry_n, blocked_n = _counts()
                pct = int(round((done_n + blocked_n) * 100 / max(1, total_tasks))) if total_tasks else 100
                self.q.put(("pct", pct))

            def _put_result(rid: str, key: str, kh: str, status: str, note: str, shot: str = "") -> None:
                self.q.put((
                    "result",
                    (kh, PLAT_LABEL.get(key, key), status, note, shot, (rid, key)),
                ))

            def _read_single_row(record_id: str) -> dict | None:
                rows = dws_client.read_records([record_id])
                for item in rows or ():
                    if isinstance(item, dict) and item.get("recordId") == record_id:
                        return item
                return None

            # P0-01 + P0-06：只要是真实发布（not dry），无论 commit 为 True 还是 False，
            # 均无条件加载待补写队列；损坏立刻阻断，命中条目强制禁止进入上传器！
            if not dry:
                try:
                    pre_entries = wb_store.list_all()
                except WritebackStoreError as exc:
                    final_phase = "failed"
                    final_reason = f"待补写队列文件损坏或不可读，已阻断本次发布以防重复上传：{exc}"
                    self.q.put(("log", f"❌ {final_reason}"))
                    raise
                for entry in pre_entries:
                    fkey = (str(entry["record_id"]).strip(), str(entry["platform"]).strip().lower())
                    forbid_upload_keys.add(fkey)
                if forbid_upload_keys:
                    filtered_publish: list[tuple[str, str]] = []
                    for rid_t, plat_t in retry_publish:
                        if (rid_t, plat_t) in forbid_upload_keys:
                            row_t = self.by_rid.get(rid_t)
                            kh_t = (ex.kuanhao_of(row_t) or "-") if row_t is not None else rid_t
                            if commit:
                                _put_result(
                                    rid_t, plat_t, kh_t, "已发布·待补录",
                                    "存在未完成的钉钉待补写记录，本次仅执行补写，严禁重复上传视频",
                                )
                                self.q.put(("log", f"[防重门禁] {kh_t}/{PLAT_LABEL.get(plat_t, plat_t)} 在待补写队列中，已禁止上传并转入纯补写"))
                            else:
                                terminal_tasks.add((rid_t, plat_t))
                                _put_result(
                                    rid_t, plat_t, kh_t, "已发布·待补录",
                                    "该行存在未补写作品ID，禁止重发（当前未勾选写回，请开启写回后补录）",
                                )
                                self.q.put(("log", f"[防重门禁] {kh_t}/{PLAT_LABEL.get(plat_t, plat_t)} 存在未补写作品ID，即使关闭写回也禁止重发"))
                                _emit_pct()
                        else:
                            filtered_publish.append((rid_t, plat_t))
                    retry_publish = filtered_publish

            with ex._publishing_scope():
                while True:
                    if _is_stopped():
                        final_phase = "stopped"
                        final_reason = "已停止自动监控"
                        break
                    round_no += 1
                    round_progress = False

                    # ---------- 阶段 A：幂等补写待写回队列（严禁重调视频上传器 + 严格读回/冲突隔离） ----------
                    if commit and not dry:
                        try:
                            cur_wb_entries = wb_store.list_all()
                        except WritebackStoreError as exc:
                            final_phase = "failed"
                            final_reason = f"待补写队列文件损坏或不可读，已阻断继续发布：{exc}"
                            self.q.put(("log", f"❌ {final_reason}"))
                            raise
                        for entry in cur_wb_entries:
                            forbid_upload_keys.add(
                                (str(entry["record_id"]).strip(), str(entry["platform"]).strip().lower())
                            )
                        active_wb_entries = [
                            e for e in cur_wb_entries
                            if (e["record_id"], e["platform"]) not in non_retryable_wb
                        ]
                        if active_wb_entries:
                            _emit_snap(
                                "writeback",
                                round_no,
                                reason=f"第 {round_no} 轮：正在补写已发布视频的钉钉记录（绝不重发视频）",
                                active=True,
                                can_retry_now=False,
                                can_stop=True,
                            )

                            def _on_wb_done(entry: dict) -> None:
                                nonlocal round_progress
                                round_progress = True
                                rid_e = entry["record_id"]
                                plat_e = entry["platform"]
                                tkey = (rid_e, plat_e)
                                non_retryable_wb.discard(tkey)
                                entry_cells = dict(entry.get("cells") or {})
                                server_row = entry.get("_server_row")
                                server_cells = (
                                    dict(server_row.get("cells") or {})
                                    if isinstance(server_row, dict) else {}
                                )
                                row_e = self.by_rid.get(rid_e)
                                if row_e is not None:
                                    row_e.setdefault("cells", {}).update(entry_cells)
                                    if server_cells:
                                        row_e["cells"].update(server_cells)
                                    kh_e = ex.kuanhao_of(row_e) or "-"
                                else:
                                    kh_e = entry.get("title") or rid_e
                                wid_e = entry.get("work_id") or "-"
                                merged_cells = dict((row_e.get("cells") or {}) if row_e is not None else entry_cells)
                                merged_cells.update(entry_cells)
                                if server_cells:
                                    merged_cells.update(server_cells)
                                # P1-07 / P1-B：补写记录或服务端同作品 ID 已属审核未通过/驳回，严禁标成「成功」或计入 done_tasks
                                is_rejected_wb = (
                                    bool(entry.get("_server_audit_rejected"))
                                    or PublishPanel._is_audit_rejected_cells(server_cells, plat_e)
                                    or PublishPanel._is_audit_rejected_cells(merged_cells, plat_e)
                                )
                                if is_rejected_wb:
                                    if tkey in task_set:
                                        audit_rejected_tasks.add(tkey)
                                    else:
                                        external_wb_audit_rejected.add(tkey)
                                    fail_txt = (
                                        ex._cell({"cells": merged_cells}, ex.PLATFORMS[plat_e]["fail"])
                                        if plat_e in ex.PLATFORMS else ""
                                    )
                                    _put_result(
                                        rid_e, plat_e, kh_e, "审核未通过",
                                        f"第 {round_no} 轮已确认审核驳回记录 · 作品id={wid_e}"
                                        + (f"；{fail_txt}" if fail_txt else ""),
                                    )
                                    self.q.put(("log", f"[补写·审核驳回] 第 {round_no} 轮确认 {kh_e}/{PLAT_LABEL.get(plat_e, plat_e)} 审核未通过（作品id={wid_e}）"))
                                else:
                                    if tkey in task_set:
                                        done_tasks.add(tkey)
                                    _put_result(
                                        rid_e, plat_e, kh_e, "成功",
                                        f"第 {round_no} 轮补写钉钉成功 · 作品id={wid_e}",
                                    )
                                    self.q.put(("log", f"[补写] 第 {round_no} 轮已补写 {kh_e}/{PLAT_LABEL.get(plat_e, plat_e)}（作品id={wid_e}）"))
                                _emit_pct()

                            def _on_wb_conflict(entry: dict, actual_wid: str) -> None:
                                rid_e = entry["record_id"]
                                plat_e = entry["platform"]
                                tkey = (rid_e, plat_e)
                                non_retryable_wb.add(tkey)
                                forbid_upload_keys.add(tkey)
                                if tkey in task_set:
                                    conflict_tasks.add(tkey)
                                row_e = self.by_rid.get(rid_e)
                                kh_e = (ex.kuanhao_of(row_e) or "-") if row_e is not None else (entry.get("title") or rid_e)
                                exp_wid = entry.get("work_id") or "-"
                                note_c = f"作品ID冲突（本地 {exp_wid} ≠ 主表 {actual_wid}），未覆盖且绝不重发，请人工核对"
                                _put_result(rid_e, plat_e, kh_e, "作品ID冲突·未覆盖·需人工核对", note_c)
                                self.q.put(("log", f"[补写冲突] {kh_e}/{PLAT_LABEL.get(plat_e, plat_e)}：{note_c}"))
                                _emit_pct()

                            def _on_wb_err(entry: dict, exc: Exception, is_net: bool) -> None:
                                rid_e = entry["record_id"]
                                plat_e = entry["platform"]
                                tkey = (rid_e, plat_e)
                                forbid_upload_keys.add(tkey)
                                row_e = self.by_rid.get(rid_e)
                                kh_e = (ex.kuanhao_of(row_e) or "-") if row_e is not None else (entry.get("title") or rid_e)
                                if is_net:
                                    _put_result(
                                        rid_e, plat_e, kh_e, "已发布·待补录",
                                        f"第 {round_no} 轮补写网络异常，待下轮继续补写（绝不重发）：{exc}",
                                    )
                                else:
                                    non_retryable_wb.add(tkey)
                                    if tkey in task_set:
                                        terminal_tasks.add(tkey)
                                    _put_result(
                                        rid_e, plat_e, kh_e, "失败",
                                        f"钉钉补写未通过校验（保留队列供人工核对，绝不重发）：{exc}",
                                    )
                                self.q.put(("log", f"[补写] {kh_e}/{PLAT_LABEL.get(plat_e, plat_e)} 补写失败：{exc}"))
                                _emit_pct()

                            wb_store.flush_all(
                                lambda r_id, cells: rowstore.write_cells(
                                    r_id, cells, allow_write=True, allow_replay=False,
                                ),
                                read_fn=_read_single_row,
                                cancel_event=handle.cancel_event,
                                global_stop=global_stop,
                                exclude_keys=non_retryable_wb,
                                on_item_done=_on_wb_done,
                                on_item_error=_on_wb_err,
                                on_item_conflict=_on_wb_conflict,
                            )
                            if _is_stopped():
                                final_phase = "stopped"
                                final_reason = "已停止自动监控"
                                break

                    # ---------- 阶段 A2（PROBE-J）：先读最新行验归属，再清理「发布中」并严查无跳列+全列读回 ----------
                    if round_no >= 2 and pending_cleanup and commit and not dry:
                        _emit_snap(
                            "reconciling",
                            round_no,
                            reason=f"第 {round_no} 轮：正在核验归属并清理 {len(pending_cleanup)} 条断网残留「发布中」预写",
                            active=True,
                            can_retry_now=False,
                            can_stop=True,
                        )
                        for tkey in list(pending_cleanup.keys()):
                            if _is_stopped():
                                break
                            rid_c, plat_c = tkey
                            cleanup_cells, expected_mark = pending_cleanup[tkey]
                            row_c = self.by_rid.get(rid_c)
                            kh_c = (ex.kuanhao_of(row_c) or "-") if row_c is not None else rid_c

                            # 1) 缺精确归属标记绝不盲覆盖
                            if not expected_mark:
                                pending_cleanup.pop(tkey, None)
                                terminal_tasks.add(tkey)
                                _put_result(
                                    rid_c, plat_c, kh_c, "需人工核对",
                                    "缺少预写归属标记，未覆盖服务端保护态、未重发，请人工核对",
                                )
                                _emit_pct()
                                continue

                            # 2) 严禁先写后读：必须先读钉钉最新行核验 work_id / 身份 / 精确归属标记
                            try:
                                fresh_c = _read_single_row(rid_c)
                            except Exception as exc:  # noqa: BLE001
                                is_net = (
                                    dws_client.is_retryable_dws_error(exc)
                                    or isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
                                )
                                if is_net:
                                    _put_result(
                                        rid_c, plat_c, kh_c, "预写待清理·网络失败",
                                        f"第 {round_no} 轮清理前读表遇网络异常，待下轮核验清理：{exc}",
                                    )
                                    self.q.put(("log", f"[预写清理] {kh_c}/{PLAT_LABEL.get(plat_c, plat_c)} 清理前读表断网，留待下轮：{exc}"))
                                else:
                                    pending_cleanup.pop(tkey, None)
                                    terminal_tasks.add(tkey)
                                    _put_result(
                                        rid_c, plat_c, kh_c, "失败",
                                        f"清理前读取钉钉主表失败（未覆盖、未重发）：{exc}",
                                    )
                                _emit_pct()
                                continue

                            if not isinstance(fresh_c, dict):
                                pending_cleanup.pop(tkey, None)
                                terminal_tasks.add(tkey)
                                _put_result(rid_c, plat_c, kh_c, "失败", "清理前查无主表记录（未覆盖、未重发）")
                                _emit_pct()
                                continue

                            pf_c = ex.PLATFORMS.get(plat_c) or {}
                            fresh_wid_c = ex._cell(fresh_c, pf_c["workid"]) if pf_c else ""
                            if fresh_wid_c:
                                pending_cleanup.pop(tkey, None)
                                forbid_upload_keys.add(tkey)
                                if row_c is not None:
                                    row_c.setdefault("cells", {}).update(fresh_c.get("cells") or {})
                                if PublishPanel._is_audit_rejected_cells(fresh_c.get("cells"), plat_c):
                                    audit_rejected_tasks.add(tkey)
                                    _put_result(
                                        rid_c, plat_c, kh_c, "审核未通过",
                                        f"清理前发现服务端已有作品id={fresh_wid_c}（审核未通过），未覆盖、未重发",
                                    )
                                else:
                                    round_progress = True
                                    done_tasks.add(tkey)
                                    _put_result(
                                        rid_c, plat_c, kh_c, "成功",
                                        f"清理前发现服务端已有作品id={fresh_wid_c}，未覆盖、跳过重发",
                                    )
                                _emit_pct()
                                continue

                            init_id_c = initial_identity.get(tkey)
                            fresh_id_c = self._task_identity(fresh_c, plat_c)
                            if init_id_c is not None and fresh_id_c != init_id_c:
                                pending_cleanup.pop(tkey, None)
                                terminal_tasks.add(tkey)
                                _put_result(
                                    rid_c, plat_c, kh_c, "需人工核对",
                                    "记录已变更（视频/账号/标题/排期与启动时不一致），未覆盖预写、未重发",
                                )
                                self.q.put(("log", f"[预写清理] {kh_c}/{PLAT_LABEL.get(plat_c, plat_c)} 身份字段已变更，禁止覆盖"))
                                _emit_pct()
                                continue

                            actual_status_c = ex._cell(fresh_c, pf_c["status"]).strip() if pf_c else ""
                            actual_fail_c = ex._cell(fresh_c, pf_c["fail"]).strip() if pf_c else ""
                            if actual_status_c != "发布中" or actual_fail_c != expected_mark.strip():
                                pending_cleanup.pop(tkey, None)
                                terminal_tasks.add(tkey)
                                _put_result(
                                    rid_c, plat_c, kh_c, "需人工核对",
                                    "保护标记或状态已变（非本任务「发布中」原标记），未覆盖、未重发，请人工核对",
                                )
                                self.q.put((
                                    "log",
                                    f"[预写清理] {kh_c}/{PLAT_LABEL.get(plat_c, plat_c)} 状态/保护标记不完全匹配"
                                    f"（当前状态={actual_status_c or '-'}，期望=发布中 + {expected_mark.strip()}），禁止覆盖",
                                ))
                                _emit_pct()
                                continue

                            # 3) 归属与身份核验全部通过后才执行 cleanup_cells 写入（严禁底层盲重放）
                            try:
                                res_c = rowstore.write_cells(
                                    rid_c, cleanup_cells, allow_write=True, allow_replay=False,
                                )
                            except Exception as exc:  # noqa: BLE001
                                is_net = (
                                    dws_client.is_retryable_dws_error(exc)
                                    or isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
                                )
                                if is_net:
                                    _put_result(
                                        rid_c, plat_c, kh_c, "预写待清理·网络失败",
                                        f"第 {round_no} 轮清理预写仍遇网络异常，待下轮继续清理：{exc}",
                                    )
                                    self.q.put(("log", f"[预写清理] {kh_c}/{PLAT_LABEL.get(plat_c, plat_c)} 清理遇网错，留待下轮：{exc}"))
                                else:
                                    pending_cleanup.pop(tkey, None)
                                    terminal_tasks.add(tkey)
                                    _put_result(
                                        rid_c, plat_c, kh_c, "失败",
                                        f"清理「发布中」预写失败（非网络错，已停止重试）：{exc}",
                                    )
                                    self.q.put(("log", f"[预写清理] {kh_c}/{PLAT_LABEL.get(plat_c, plat_c)} 清理失败：{exc}"))
                                _emit_pct()
                                continue

                            # 4) 清理结果严格三项验收：① verified is True ② 无任意目标列被 skipped ③ 写后重读全列一致
                            skipped_c = {str(x) for x in ((res_c.get("skipped") or ()) if isinstance(res_c, dict) else ())}
                            hit_skipped_c = set(cleanup_cells.keys()) & skipped_c
                            if not (isinstance(res_c, dict) and res_c.get("verified") is True) or hit_skipped_c:
                                pending_cleanup.pop(tkey, None)
                                terminal_tasks.add(tkey)
                                why_c = (
                                    f"清理预写目标列被跳过：{sorted(hit_skipped_c)}"
                                    if hit_skipped_c
                                    else "清理「发布中」预写未返回读回确认（verified != True）"
                                )
                                _put_result(rid_c, plat_c, kh_c, "失败", f"{why_c}，已阻断重发交人工核对")
                                self.q.put(("log", f"[预写清理] {kh_c}/{PLAT_LABEL.get(plat_c, plat_c)} 验收未通过：{why_c}"))
                                _emit_pct()
                                continue

                            try:
                                after_c = _read_single_row(rid_c)
                            except Exception as exc:  # noqa: BLE001
                                is_net = (
                                    dws_client.is_retryable_dws_error(exc)
                                    or isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
                                )
                                if is_net:
                                    _put_result(
                                        rid_c, plat_c, kh_c, "预写待清理·网络失败",
                                        f"清理后独立读回遇网错，留待下轮核验：{exc}",
                                    )
                                else:
                                    pending_cleanup.pop(tkey, None)
                                    terminal_tasks.add(tkey)
                                    _put_result(rid_c, plat_c, kh_c, "失败", f"清理后读回失败（未重发）：{exc}")
                                _emit_pct()
                                continue

                            if not isinstance(after_c, dict) or not _row_matches_cells(after_c, cleanup_cells):
                                pending_cleanup.pop(tkey, None)
                                terminal_tasks.add(tkey)
                                _put_result(
                                    rid_c, plat_c, kh_c, "失败",
                                    "清理后独立读回与目标清理列不一致，已阻断重发交人工核对",
                                )
                                _emit_pct()
                                continue

                            round_progress = True
                            pending_cleanup.pop(tkey, None)
                            if row_c is not None:
                                row_c.setdefault("cells", {}).update(after_c.get("cells") or cleanup_cells)
                            if tkey not in forbid_upload_keys and tkey not in retry_publish:
                                retry_publish.append(tkey)
                            self.q.put(("log", f"[预写清理] {kh_c}/{PLAT_LABEL.get(plat_c, plat_c)} 归属核验与写后读回全部通过，放行安全重试"))
                            _emit_pct()
                        if _is_stopped():
                            final_phase = "stopped"
                            final_reason = "已停止自动监控"
                            break

                    # ---------- 阶段 B：受限只读反查「待核对」条目（第 2 轮起，最多 3 轮，绝不重发） ----------
                    if round_no >= 2 and readonly_recheck:
                        _emit_snap(
                            "reconciling",
                            round_no,
                            reason=f"第 {round_no} 轮：正在只读反查 {len(readonly_recheck)} 条待核对记录（绝不重发）",
                            active=True,
                            can_retry_now=False,
                            can_stop=True,
                        )
                        all_rows_snapshot = list(self.by_rid.values())
                        for tkey in list(readonly_recheck.keys()):
                            if _is_stopped():
                                break
                            rid_r, plat_r = tkey
                            row_r = self.by_rid.get(rid_r)
                            if row_r is None:
                                readonly_recheck.pop(tkey, None)
                                terminal_tasks.add(tkey)
                                _emit_pct()
                                continue
                            kh_r = ex.kuanhao_of(row_r) or "-"
                            attempts = readonly_recheck.get(tkey, 0) + 1
                            readonly_recheck[tkey] = attempts
                            recheck_msg = ""
                            try:
                                recheck_msg = str(recheck.recheck_row(row_r, all_rows_snapshot) or "")
                            except Exception as exc:  # noqa: BLE001
                                recheck_msg = f"只读反查异常：{exc}"
                            wid_now = (
                                ex._cell(row_r, ex.PLATFORMS[plat_r]["workid"])
                                if plat_r in ex.PLATFORMS else ""
                            )
                            fail_now = (
                                ex._cell(row_r, ex.PLATFORMS[plat_r]["fail"])
                                if plat_r in ex.PLATFORMS else ""
                            )
                            is_audit_rejected = PublishPanel._is_audit_rejected_cells(
                                row_r.get("cells"), plat_r, recheck_msg,
                            )
                            if is_audit_rejected:
                                readonly_recheck.pop(tkey, None)
                                audit_rejected_tasks.add(tkey)
                                _put_result(
                                    rid_r, plat_r, kh_r, "审核未通过",
                                    f"只读反查确认作品审核未通过（作品id={wid_now or '-'}）：{fail_now or recheck_msg}",
                                )
                                self.q.put(("log", f"[只读反查] {kh_r}/{PLAT_LABEL.get(plat_r, plat_r)} 审核未通过：{recheck_msg or fail_now}"))
                            elif wid_now or recheck_msg.startswith("已确认 "):
                                round_progress = True
                                readonly_recheck.pop(tkey, None)
                                done_tasks.add(tkey)
                                _put_result(
                                    rid_r, plat_r, kh_r, "成功",
                                    f"第 {round_no} 轮只读反查确认成功 · 作品id={wid_now or '-'}",
                                )
                                self.q.put(("log", f"[只读反查] {kh_r}/{PLAT_LABEL.get(plat_r, plat_r)} 已核销：{recheck_msg or wid_now}"))
                            elif attempts >= max_readonly_recheck:
                                readonly_recheck.pop(tkey, None)
                                recheck_overflow_tasks.add(tkey)
                                _put_result(
                                    rid_r, plat_r, kh_r, "待核对",
                                    f"连续 {max_readonly_recheck} 轮只读反查未索引，已转交 30 分钟后台自动复查（绝不重发）：{recheck_msg}",
                                )
                                self.q.put(("log", f"[只读反查] {kh_r} 连续 {max_readonly_recheck} 轮未索引，移出循环转交后台复查"))
                            else:
                                _put_result(
                                    rid_r, plat_r, kh_r, "待核对",
                                    f"第 {attempts}/{max_readonly_recheck} 次只读反查暂未索引，等待下轮反查：{recheck_msg}",
                                )
                            _emit_pct()
                        if _is_stopped():
                            final_phase = "stopped"
                            final_reason = "已停止自动监控"
                            break

                    # ---------- 阶段 C：执行本轮待发布队列（P1-06 重读校验 + P1-10 逐平台取消 + 2 次熔断跨轮接力） ----------
                    if retry_publish:
                        _emit_snap(
                            "running",
                            round_no,
                            reason=(
                                f"正在执行第 {round_no} 轮发布（待处理 {len(retry_publish)} 项）"
                                if round_no >= 2
                                else f"正在发布（共 {len(retry_publish)} 项）"
                            ),
                            active=True,
                            can_retry_now=False,
                            can_stop=True,
                        )
                        round_net_paused: dict[tuple[str, str], str] = {}
                        net_fail_streak: dict[tuple[str, str], int] = {}
                        net_first_reason: dict[tuple[str, str], str] = {}
                        next_retry_publish: list[tuple[str, str]] = []
                        round_fresh_cache: dict[str, dict | None] = {}

                        # 按行聚合，保持原序
                        grouped: list[tuple[str, list[str]]] = []
                        by_row_idx: dict[str, int] = {}
                        for rid_t, plat_t in retry_publish:
                            if (rid_t, plat_t) in forbid_upload_keys:
                                continue
                            idx = by_row_idx.get(rid_t)
                            if idx is None:
                                by_row_idx[rid_t] = len(grouped)
                                grouped.append((rid_t, [plat_t]))
                            elif plat_t not in grouped[idx][1]:
                                grouped[idx][1].append(plat_t)

                        for g_idx, (rid, plats) in enumerate(grouped):
                            if _is_stopped():
                                for rem_rid, rem_plats in grouped[g_idx:]:
                                    for rem_k in rem_plats:
                                        next_retry_publish.append((rem_rid, rem_k))
                                final_phase = "stopped"
                                final_reason = "已停止自动监控"
                                break
                            row = self.by_rid.get(rid)
                            if row is None:
                                continue
                            kh = ex.kuanhao_of(row) or "-"
                            exec_plats: list[str] = []
                            for key in plats:
                                if (rid, key) in forbid_upload_keys:
                                    continue
                                acc = ex.account_for(row, key)
                                acc_key = (key, acc)
                                if acc_key in paused_login_accounts:
                                    reason_l = paused_login_accounts[acc_key]
                                    paused_login_tasks.add((rid, key))
                                    _put_result(
                                        rid, key, kh, "已暂停",
                                        f"账号「{acc}」登录失效已暂停（{reason_l}），请扫码后重试",
                                    )
                                    _emit_pct()
                                    continue
                                if acc_key in round_net_paused:
                                    reason_n = round_net_paused[acc_key]
                                    if not dry:
                                        next_retry_publish.append((rid, key))
                                    _put_result(
                                        rid, key, kh, "待自动重试",
                                        f"本轮账号「{acc}」网络异常暂缓（{reason_n}），下轮自动接力",
                                    )
                                    _emit_pct()
                                    continue
                                exec_plats.append(key)

                            if not exec_plats:
                                continue

                            # P1-06：第 2 轮起真实重试前必重读钉钉最新行，核验 work_id / 审核驳回 / 保护标记 / 关键身份字段
                            if round_no >= 2 and not dry:
                                if rid not in round_fresh_cache:
                                    try:
                                        round_fresh_cache[rid] = _read_single_row(rid)
                                    except Exception as exc:  # noqa: BLE001
                                        is_net = (
                                            dws_client.is_retryable_dws_error(exc)
                                            or isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
                                        )
                                        for key in exec_plats:
                                            if is_net:
                                                next_retry_publish.append((rid, key))
                                                _put_result(
                                                    rid, key, kh, "待自动重试",
                                                    f"第 {round_no} 轮重试前重读主表断网，推迟至下轮（绝不拿旧快照重发）：{exc}",
                                                )
                                            else:
                                                terminal_tasks.add((rid, key))
                                                _put_result(
                                                    rid, key, kh, "失败",
                                                    f"重试前重读钉钉主表失败（未重发）：{exc}",
                                                )
                                            _emit_pct()
                                        continue
                                fresh_row = round_fresh_cache[rid]
                                if not isinstance(fresh_row, dict):
                                    for key in exec_plats:
                                        terminal_tasks.add((rid, key))
                                        _put_result(rid, key, kh, "失败", "主表中已找不到该记录，已阻断重发")
                                        _emit_pct()
                                    continue

                                verified_plats: list[str] = []
                                for key in exec_plats:
                                    if key in ex.PLATFORMS:
                                        fresh_wid = ex._cell(fresh_row, ex.PLATFORMS[key]["workid"])
                                        if fresh_wid:
                                            forbid_upload_keys.add((rid, key))
                                            row.setdefault("cells", {}).update(fresh_row.get("cells") or {})
                                            # P1-07：他端已有 work_id 同样检查是否审核未通过
                                            if PublishPanel._is_audit_rejected_cells(fresh_row.get("cells"), key):
                                                audit_rejected_tasks.add((rid, key))
                                                fail_f = ex._cell(fresh_row, ex.PLATFORMS[key]["fail"])
                                                _put_result(
                                                    rid, key, kh, "审核未通过",
                                                    f"他端已有作品id={fresh_wid}（审核未通过），本次跳过绝不重发"
                                                    + (f"：{fail_f}" if fail_f else ""),
                                                )
                                                self.q.put(("log", f"[重读·审核驳回] {kh}/{PLAT_LABEL.get(key, key)} 服务端作品id={fresh_wid} 审核未通过，跳过重发"))
                                            else:
                                                round_progress = True
                                                done_tasks.add((rid, key))
                                                _put_result(
                                                    rid, key, kh, "成功",
                                                    f"他端已发布（作品id={fresh_wid}），本次跳过绝不重发",
                                                )
                                                self.q.put(("log", f"[重读防重] {kh}/{PLAT_LABEL.get(key, key)} 服务端已有作品id={fresh_wid}，跳过重发"))
                                            _emit_pct()
                                            continue
                                        if ex._has_pending_marker(fresh_row, key):
                                            recheck_overflow_tasks.add((rid, key))
                                            row.setdefault("cells", {}).update(fresh_row.get("cells") or {})
                                            _put_result(
                                                rid, key, kh, "待核对",
                                                "重读发现服务端存在待核对/发布中保护标记，已阻断重发交人工核对",
                                            )
                                            self.q.put(("log", f"[重读防重] {kh}/{PLAT_LABEL.get(key, key)} 存在保护标记，阻断重发"))
                                            _emit_pct()
                                            continue
                                    init_id = initial_identity.get((rid, key))
                                    fresh_id = self._task_identity(fresh_row, key)
                                    if init_id is not None and fresh_id != init_id:
                                        terminal_tasks.add((rid, key))
                                        _put_result(
                                            rid, key, kh, "需人工核对",
                                            "记录已变更（视频/账号/标题/排期与启动时不一致），未重发",
                                        )
                                        self.q.put(("log", f"[重读防漂移] {kh}/{PLAT_LABEL.get(key, key)} 关键字段已变更，阻断重发"))
                                        _emit_pct()
                                        continue
                                    verified_plats.append(key)

                                if not verified_plats:
                                    continue
                                row.setdefault("cells", {}).update(fresh_row.get("cells") or {})
                                exec_plats = verified_plats

                            if _is_stopped():
                                final_phase = "stopped"
                                final_reason = "已停止自动监控"
                                break

                            try:
                                with contextlib.redirect_stdout(tee):
                                    outs = ex.execute_row(
                                        row,
                                        mode=mode,
                                        commit=commit,
                                        confirm_public=not dry,
                                        platforms=exec_plats,
                                        ignore_status=True,
                                        cancel_event=handle.cancel_event,
                                    )
                            except Exception as exc:  # noqa: BLE001
                                for key in exec_plats:
                                    terminal_tasks.add((rid, key))
                                    _put_result(
                                        rid, key, kh, "失败",
                                        f"{type(exc).__name__}: {exc}",
                                        diag.report_hint("执行单行发布", exc),
                                    )
                                    _emit_pct()
                                continue

                            for key, res in outs.items():
                                acc = ex.account_for(row, key)
                                acc_key = (key, acc)
                                outcome = ex.classify_publish_outcome(key, res, row)
                                detail_log = res.get("log") or ""

                                # 维护本轮 2 次网络熔断计数（按 (platform, account) 隔离；仅可重试网络异常累计）
                                if (
                                    outcome in ("retry_publish", "retry_cleanup_and_publish")
                                    and res.get("pause_account")
                                    and str(res.get("pause_kind") or "").strip().lower() == "network"
                                ):
                                    pause_reason = str(res.get("pause_reason") or res.get("error") or "").strip()
                                    streak = net_fail_streak.get(acc_key, 0) + 1
                                    net_fail_streak[acc_key] = streak
                                    if pause_reason and acc_key not in net_first_reason:
                                        net_first_reason[acc_key] = pause_reason
                                    if streak < 2:
                                        self.q.put((
                                            "log",
                                            f"[{PLAT_LABEL.get(key, key)}] 账号「{acc}」偶发 1 次网络异常，将继续尝试下一条（连续 2 次暂缓本轮并转入下轮自动重试）",
                                        ))
                                    else:
                                        first_r = net_first_reason.get(acc_key, "")
                                        if first_r and pause_reason and pause_reason != first_r:
                                            final_r = f"{first_r}；随后：{pause_reason}"[:90]
                                        else:
                                            final_r = first_r or pause_reason
                                        round_net_paused[acc_key] = final_r
                                        self.q.put((
                                            "log",
                                            f"[{PLAT_LABEL.get(key, key)}] 账号「{acc}」连续 2 次网络异常，本轮剩余任务暂缓并保留至下轮自动接力"
                                            + (f"（{final_r}）" if final_r else ""),
                                        ))
                                elif outcome not in ("retry_publish", "retry_cleanup_and_publish") and not (
                                    res.get("action") == "skip" or res.get("skipped_platform")
                                ):
                                    net_fail_streak.pop(acc_key, None)
                                    net_first_reason.pop(acc_key, None)

                                if outcome == "done":
                                    round_progress = True
                                    done_tasks.add((rid, key))
                                    if res.get("skipped_platform"):
                                        _put_result(rid, key, kh, "跳过", "该平台没有演练模式，跑一次就是真发")
                                    elif res.get("action") == "skip":
                                        _put_result(rid, key, kh, "跳过", res.get("reason", ""))
                                    else:
                                        wid = res.get("work_id") or "-"
                                        if res.get("dry_run"):
                                            note = "演练完成（未提交）"
                                        elif round_no >= 2:
                                            note = f"第 {round_no} 轮自动重试成功 · 作品id={wid}"
                                        else:
                                            note = f"作品id={wid}"
                                        _put_result(rid, key, kh, "成功", note, detail_log)
                                elif outcome == "audit_rejected":
                                    # P1-07：审核未通过绝不标绿成「成功」，绝不重发
                                    audit_rejected_tasks.add((rid, key))
                                    forbid_upload_keys.add((rid, key))
                                    note = str(res.get("error") or f"作品id={res.get('work_id') or '-'}；审核未通过")
                                    _put_result(rid, key, kh, "审核未通过", note, detail_log)
                                    self.q.put(("log", f"[审核驳回] {kh}/{PLAT_LABEL.get(key, key)} 审核未通过（不重发）：{note}"))
                                elif outcome == "retry_writeback":
                                    wid = str(res.get("work_id") or "").strip()
                                    wb_cells = res.get("writeback_cells")
                                    forbid_upload_keys.add((rid, key))
                                    if (not wb_cells) and wid and key in ex.PLATFORMS:
                                        pf = ex.PLATFORMS[key]
                                        wb_cells = {pf["workid"]: wid, pf["status"]: "已发布", pf["fail"]: ""}
                                    if commit and wb_cells:
                                        wb_store.record(
                                            rid, key, wid, wb_cells,
                                            title=ex.dws.row_value(row, "标题"),
                                        )
                                        _put_result(
                                            rid, key, kh, "已发布·待补录",
                                            f"视频已发布（作品id={wid or '-'}），待下轮纯补写钉钉（绝不重发）",
                                            detail_log,
                                        )
                                        self.q.put(("log", f"[防重] {kh}/{PLAT_LABEL.get(key, key)} 已落盘待补写（作品id={wid or '-'}），下轮仅补写钉钉"))
                                    else:
                                        done_tasks.add((rid, key))
                                        _put_result(rid, key, kh, "已发布·待补录", f"作品id={wid or '-'}", detail_log)
                                elif outcome == "retry_cleanup_and_publish":
                                    cleanup_cells = dict(res.get("cleanup_cells") or {})
                                    cleanup_expected_mark = str(res.get("cleanup_expected_mark") or "").strip()
                                    if cleanup_cells and cleanup_expected_mark and not dry:
                                        pending_cleanup[(rid, key)] = (cleanup_cells, cleanup_expected_mark)
                                        _put_result(
                                            rid, key, kh, "预写待清理·网络失败",
                                            f"第 {round_no} 轮提交前断网且预写未清理，下轮将先核验归属并清理钉钉「发布中」后再安全重发",
                                            detail_log,
                                        )
                                        self.q.put(("log", f"[预写清理] {kh}/{PLAT_LABEL.get(key, key)} 进入预写清理队列（标记：{cleanup_expected_mark}）"))
                                    elif cleanup_cells and not cleanup_expected_mark and not dry:
                                        terminal_tasks.add((rid, key))
                                        _put_result(
                                            rid, key, kh, "需人工核对",
                                            "缺少预写归属标记，绝不盲目覆盖服务端保护态，请人工核对",
                                            detail_log,
                                        )
                                    else:
                                        terminal_tasks.add((rid, key))
                                        _put_result(rid, key, kh, "失败", str(res.get("error") or "发布失败"), detail_log)
                                elif outcome == "readonly_recheck":
                                    readonly_recheck[(rid, key)] = readonly_recheck.get((rid, key), 0)
                                    forbid_upload_keys.add((rid, key))
                                    _put_result(
                                        rid, key, kh, "待核对",
                                        "已提交待核对，下轮自动只读反查核销（绝不重发视频）",
                                        detail_log,
                                    )
                                    self.q.put(("log", f"[防重] {kh}/{PLAT_LABEL.get(key, key)} 进入只读反查队列（最多 {max_readonly_recheck} 轮，绝不重发）"))
                                elif outcome == "retry_publish":
                                    if not dry:
                                        next_retry_publish.append((rid, key))
                                    else:
                                        terminal_tasks.add((rid, key))
                                    err_txt = str(res.get("error") or res.get("pause_reason") or "网络异常").strip()
                                    _put_result(
                                        rid, key, kh,
                                        "待自动重试" if not dry else "失败",
                                        (f"第 {round_no} 轮提交前网络异常，待下轮自动重试：{err_txt}" if not dry else err_txt),
                                        detail_log,
                                    )
                                elif outcome == "pause_login":
                                    reason_l = str(res.get("pause_reason") or res.get("error") or "登录态已失效，请重新扫码").strip()
                                    paused_login_accounts[acc_key] = reason_l
                                    paused_login_tasks.add((rid, key))
                                    kept_next: list[tuple[str, str]] = []
                                    for nr, nk in next_retry_publish:
                                        nrow = self.by_rid.get(nr)
                                        nacc = ex.account_for(nrow, nk) if nrow is not None else ""
                                        if (nk, nacc) == acc_key:
                                            paused_login_tasks.add((nr, nk))
                                            nkh = (ex.kuanhao_of(nrow) or "-") if nrow is not None else nr
                                            _put_result(nr, nk, nkh, "已暂停", f"账号「{acc}」登录失效已暂停（{reason_l}）")
                                        else:
                                            kept_next.append((nr, nk))
                                    next_retry_publish = kept_next
                                    _put_result(rid, key, kh, "已暂停", f"账号「{acc}」登录失效已暂停：{reason_l}", detail_log)
                                    self.q.put(("log", f"[登录失效] {PLAT_LABEL.get(key, key)} 账号「{acc}」登录已失效，已移出重试队列：{reason_l}"))
                                    _emit_snap(
                                        "paused_login",
                                        round_no,
                                        reason=f"{PLAT_LABEL.get(key, key)} 账号「{acc}」登录失效，已暂停该账号，其他账号继续执行",
                                        detail=reason_l,
                                        active=True,
                                        can_retry_now=False,
                                        can_stop=True,
                                    )
                                else:
                                    terminal_tasks.add((rid, key))
                                    note = str(res.get("error") or "发布失败")
                                    if not detail_log and not res.get("precheck_blocked"):
                                        detail_log = diag.report_hint(f"{PLAT_LABEL.get(key, key)}发布失败", RuntimeError(note))
                                    _put_result(
                                        rid, key, kh,
                                        res.get("display_status") or "失败",
                                        note,
                                        detail_log,
                                    )
                                _emit_pct()

                            if _is_stopped():
                                final_phase = "stopped"
                                final_reason = "已停止自动监控"
                                break

                        retry_publish = next_retry_publish

                    # ---------- 阶段 D：判定是否闭环或进入可中断退避等待 ----------
                    if _is_stopped():
                        final_phase = "stopped"
                        final_reason = "已停止自动监控"
                        break

                    wb_rem = _wb_retryable_count()
                    pending_total = len(retry_publish) + len(pending_cleanup) + wb_rem + len(readonly_recheck)
                    if dry or pending_total == 0:
                        _done_n, _retry_n, blocked_n = _counts()
                        fail_or_rej = len(terminal_tasks) + len(audit_rejected_tasks) + len(conflict_tasks)
                        final_reason = _summary_text(round_no)
                        if paused_login_accounts:
                            final_phase = "paused_login"
                            acc_summary = "；".join(
                                f"{PLAT_LABEL.get(k, k)}「{a}」：{r}"
                                for (k, a), r in paused_login_accounts.items()
                            )
                            final_detail = f"登录失效账号：{acc_summary}"
                        elif fail_or_rej > 0 or external_wb_audit_rejected:
                            final_phase = "failed"
                        else:
                            final_phase = "done"
                        break

                    if round_progress:
                        handle.record_progress()
                    delay = handle.next_backoff_delay(made_progress=round_progress)
                    parts = []
                    if retry_publish:
                        parts.append(f"待重试 {len(retry_publish)} 条")
                    if pending_cleanup:
                        parts.append(f"待清理预写 {len(pending_cleanup)} 条")
                    if wb_rem:
                        parts.append(f"待补写 {wb_rem} 条")
                    if readonly_recheck:
                        parts.append(f"待只读反查 {len(readonly_recheck)} 条")
                    wait_reason = "第 %d 轮结束，%s，等待自动重试" % (round_no, " / ".join(parts))
                    wait_detail = (
                        f"另有 {len(paused_login_accounts)} 个登录失效账号已暂停"
                        if paused_login_accounts
                        else "网络恢复后自动续传，已完成与待补写视频绝不重复发布"
                    )
                    self.q.put(("log", f"[监控] {wait_reason}（约 {int(round(delay))} 秒后进入第 {round_no + 1} 轮）"))

                    def _on_tick(rem: int) -> None:
                        _emit_snap(
                            "waiting",
                            round_no,
                            reason=wait_reason,
                            detail=wait_detail,
                            countdown_sec=rem,
                            active=True,
                            can_retry_now=True,
                            can_stop=True,
                        )

                    _on_tick(max(1, int(round(delay))) if delay > 0 else 0)
                    wait_res = handle.wait_interruptible(
                        delay,
                        global_stop=global_stop,
                        tick_cb=_on_tick,
                    )
                    if wait_res == "stopped":
                        final_phase = "stopped"
                        final_reason = "已停止自动监控"
                        break
                    if wait_res == "retry_now":
                        self.q.put(("log", f"[监控] 用户点击「立即重试」，马上开始第 {round_no + 1} 轮…"))
        except (MonitorStopped, WorkStopped):
            final_phase = "stopped"
            final_reason = "已停止自动监控"
            raise
        except BaseException as exc:
            final_phase = "failed"
            final_reason = f"发布监控异常：{exc}"
            raise
        finally:
            finished_ok = False
            try:
                _emit_snap(
                    final_phase,
                    max(1, round_no),
                    reason=final_reason,
                    detail=final_detail,
                    countdown_sec=0,
                    active=False,
                    can_retry_now=False,
                    can_stop=False,
                )
                finished_ok = True
            except Exception:
                finished_ok = False
            if not finished_ok:
                try:
                    hub.finish(handle.task_id)
                except Exception:
                    pass
            if getattr(self, "_monitor_handle", None) is handle:
                self._monitor_handle = None

        done_n, retry_n, blocked_n = _counts()
        return {
            "rounds": round_no,
            "done": done_n,
            "retryable": retry_n,
            "blocked": blocked_n,
            "audit_rejected": len(audit_rejected_tasks),
            "external_wb_audit_rejected": len(external_wb_audit_rejected),
            "has_blocking": bool(blocked_n > 0 or external_wb_audit_rejected),
            "conflicts": len(conflict_tasks),
            "pending_recheck": len(recheck_overflow_tasks),
            "terminal_failed": len(terminal_tasks),
            "paused_login_accounts": dict(paused_login_accounts),
            "phase": final_phase,
            "summary": final_reason,
        }

    def _run_rows(self, picked, dry: bool, commit: bool, tee) -> None:
        mode = "dry-run" if dry else "publish"
        paused_accounts: dict[str, str] = {}
        net_fail_streak: dict[str, int] = {}
        net_first_reason: dict[str, str] = {}
        with ex._publishing_scope():
            for rid, plats in picked:
                if stopping():
                    self.q.put(("log", "正在退出：当前发布结果已处理，后续记录未启动。"))
                    break
                row = self.by_rid.get(rid)
                if row is None:
                    continue
                kh = ex.kuanhao_of(row) or "-"
                account = ex.account_for(row, "tmall")
                if "tmall" in plats and account in paused_accounts:
                    pause_reason = paused_accounts[account]
                    pause_note = (
                        f"本批该账号因网络或登录异常暂停（{pause_reason}），恢复后可重新选择这条。"
                        if pause_reason
                        else "本批该账号因网络或登录异常暂停，恢复后可重新选择这条。"
                    )
                    self.q.put(("result", (kh, "光合", "未提交", pause_note, "")))
                    plats = [k for k in plats if k != "tmall"]
                    if not plats:
                        continue
                try:
                    with contextlib.redirect_stdout(tee):
                        outs = ex.execute_row(row, mode=mode, commit=commit,
                                              confirm_public=not dry, platforms=plats,
                                              ignore_status=True)
                except Exception as exc:  # noqa: BLE001
                    self.q.put(("result", (kh, "全部", "失败",
                                           f"{type(exc).__name__}: {exc}", diag.report_hint("执行单行发布", exc))))
                    continue
                for key, res in outs.items():
                    if res.get("skipped_platform"):
                        self.q.put(("result", (kh, PLAT_LABEL[key], "跳过",
                                               "该平台没有演练模式，跑一次就是真发", "")))
                        continue
                    if res.get("action") == "skip":
                        self.q.put(("result", (kh, PLAT_LABEL[key], "跳过",
                                               res.get("reason", ""), "")))
                        continue
                    ok = bool(res.get("ok"))
                    note = res.get("error") or ("演练完成（未提交）" if res.get("dry_run")
                                                else f"作品id={res.get('work_id') or '-'}")
                    detail_log = res.get("log") or ""
                    if not ok and not detail_log and not res.get("precheck_blocked"):
                        detail_log = diag.report_hint(f"{PLAT_LABEL[key]}发布失败", RuntimeError(note))
                    self.q.put(("result", (kh, PLAT_LABEL[key], res.get("display_status") or ("成功" if ok else "失败"),
                                           note, detail_log)))
                    if key == "tmall":
                        if res.get("pause_account"):
                            pause_kind = str(res.get("pause_kind") or "").strip().lower()
                            pause_reason = str(res.get("pause_reason") or "").strip()
                            if pause_kind == "network":
                                streak = net_fail_streak.get(account, 0) + 1
                                net_fail_streak[account] = streak
                                if pause_reason and account not in net_first_reason:
                                    net_first_reason[account] = pause_reason
                                if streak < 2:
                                    self.q.put((
                                        "log",
                                        f"[光合] 账号「{account}」偶发 1 次网络异常，将继续尝试下一条（连续 2 次才暂停本批）",
                                    ))
                                else:
                                    first_reason = net_first_reason.get(account, "")
                                    if first_reason and pause_reason and pause_reason != first_reason:
                                        final_reason = f"{first_reason}；随后：{pause_reason}"[:90]
                                    else:
                                        final_reason = first_reason or pause_reason
                                    paused_accounts[account] = final_reason
                                    self.q.put((
                                        "log",
                                        f"[光合] 账号「{account}」连续 2 次网络异常，本批剩余光合任务已暂停"
                                        + (f"（{final_reason}）" if final_reason else ""),
                                    ))
                            else:
                                # 登录失效（pause_kind == "login"）或未显式提供 pause_kind 的旧兼容路径：1 次即熔断
                                paused_accounts[account] = pause_reason
                        else:
                            # 光合成功或普通业务失败（非 skip）证明网络已通，清零连续网络异常计数
                            net_fail_streak.pop(account, None)
                            net_first_reason.pop(account, None)

    # ---------- 事件 ----------
    def _poll(self) -> None:
        logs = []
        deadline = time.perf_counter() + .012
        last_status = None
        def flush():
            nonlocal last_status
            if logs:
                from . import runlog
                text = "\n".join(logs)
                self.log.insert("end", text + "\n")
                runlog.record("发布执行", text)
                logs.clear()
            if last_status is not None:
                if isinstance(last_status, tuple):
                    self.app.status(*last_status)
                else:
                    self.status_var.set(str(last_status))
                last_status = None
        try:
            while time.perf_counter() < deadline:
                item = self.q.get_nowait()
                kind, payload = item[0], item[1]
                if kind == "log":
                    logs.append(str(payload))
                    continue
                if kind == "status":
                    last_status = payload
                    continue
                flush()
                if kind == "result":
                    if len(payload) >= 6:
                        kh, plat, ok, note, shot, rkey = payload[:6]  # type: ignore[misc]
                        formatted = (kh, plat, ok, note + ("  |  " + shot if shot else ""))
                        self.res_table.upsert(rkey, formatted)
                        self.rtree.upsert(rkey, formatted)
                    else:
                        kh, plat, ok, note, shot = payload  # type: ignore[misc]
                        formatted = (kh, plat, ok, note + ("  |  " + shot if shot else ""))
                        self.res_table.add(formatted)
                        self.rtree.add(formatted)
                    self.res_hint.configure(text=f"{len(self.rtree.order)} 行已执行")
                elif kind == "pct":
                    self._set_pct(int(payload))
                elif kind == "rows":
                    payload, on_done = payload  # type: ignore[misc]
                    self._apply_rows(payload)
                    if on_done:
                        try:
                            on_done()
                        except Exception:
                            pass
                elif kind == "thumbs":
                    self._apply_thumbs(dict(payload))
                elif kind == "scope":
                    total, kept, pubs, notbatch, only_batch = payload  # type: ignore[misc]
                    self.log.line(f"读表范围：{'本批（刚写入的）' if only_batch else '全部未发布行'}"
                                  f" · 主表 {total} 行 → 列出 {kept} 行"
                                  f"（已发布 {pubs} 行不读取"
                                  + (f"，非本批 {notbatch} 行不读取" if notbatch else "") + "）",
                                  "dim")
                elif kind == "monitor_stopped":
                    self._release_run_ui(allow_run=not self.app.workers.stop.is_set())
                    self.log_state.configure(text="已停止监控")
                    self.app.status_done("已停止监控")
                    if hasattr(self.app, "notify_publish_finished"):
                        self.app.notify_publish_finished()
                elif kind == "stopped":
                    if not self.app.workers.stop.is_set():
                        self._release_run_ui(allow_run=True)
                        self.log_state.configure(text="后台任务已中断，部分操作结果待核对（请勿盲目重复提交）")
                        self.app.status_done("后台任务已中断，请核对结果")
                        if hasattr(self.app, "notify_publish_finished"):
                            self.app.notify_publish_finished()
                    else:
                        self._release_run_ui(allow_run=False)
                        self.log_state.configure(text="已安全停止，后续任务未启动")
                elif kind == "done":
                    summary_info = payload if isinstance(payload, dict) else {}
                    blocked_n = int(summary_info.get("blocked", 0) or 0)
                    ext_rej_n = int(summary_info.get("external_wb_audit_rejected", 0) or 0)
                    has_blocking = bool(summary_info.get("has_blocking", False))
                    phase_val = str(summary_info.get("phase") or "done")
                    summary_msg = str(summary_info.get("summary") or "发布完成")
                    self._release_run_ui(allow_run=True)
                    self._set_pct(100)
                    if blocked_n > 0 or ext_rej_n > 0 or has_blocking or phase_val != "done":
                        self.log_state.configure(text=summary_msg)
                        self.app.status_done(summary_msg)
                    else:
                        self.log_state.configure(text="完成")
                        self.app.status_done(summary_msg)
                        self.app.mark_done(7)
                    if hasattr(self.app, "notify_publish_finished"):
                        self.app.notify_publish_finished()
                elif kind == "error":
                    self._release_run_ui(allow_run=True)
                    self.log_state.configure(text="失败")
                    if hasattr(self.app, "notify_publish_finished"):
                        self.app.notify_publish_finished()
                    ui.error(self, "发布失败", diag.body(payload, "发布失败"))
        except queue.Empty:
            pass
        try:
            flush()
            self.app.after(1 if not self.q.empty() else 50, self._poll)
        except Exception:
            pass


class _PubRow(tk.Canvas):
    """9 列清单的一行：内容 54 + 底部 1px 分隔线 = 55。"""

    H = 55

    def __init__(self, master, panel: PublishPanel, rid: str, row: dict, idx: int):
        self._bg = T.CARD if idx % 2 == 0 else "#FAFAFC"
        super().__init__(master, bg=self._bg, highlightthickness=0, bd=0, height=self.H)
        self.panel, self.rid, self.row = panel, rid, row
        self._thumb = None
        self._hits: list[tuple[int, int, str]] = []
        self.bind("<Configure>", lambda e: self.redraw())
        self.bind("<Button-1>", self._click)
        self.configure(cursor="hand2")

    def _geom(self):
        W = self.winfo_width()
        pad, gap = 14, 8
        widths = [34, 38, 46, 84, 0, 86, 86, 76, 168]
        fixed = sum(widths)
        widths[4] = max(120, W - pad * 2 - fixed - gap * 8)
        x = [pad]
        for i in range(9):
            x.append(x[-1] + widths[i] + gap)
        return x, widths

    def destroy(self):
        self._thumb = None
        super().destroy()

    def redraw(self):
        if not T._alive(self):
            return
        try:
            self.delete("all")
            self._hits = []
            W, H = self.winfo_width(), self.winfo_height()
            if W < 40:
                return
            x, w = self._geom()
            cy = H / 2
            sel = bool(self.panel.checked.get(self.rid))
            if sel:
                self.create_rectangle(0, 0, W, H, fill="#F8F6FF", outline="")
                self.create_rectangle(0, 0, 3, H, fill=T.PRIMARY, outline="")
            # 发
            bx, by = x[0] + 4, cy - 8.5
            if sel:
                T.round_rect(self, bx, by, bx + 17, by + 17, 5, fill=T.PRIMARY, outline=T.PRIMARY)
                self.create_text(bx + 8.5, by + 9, text="✓", fill="#FFFFFF", font=T.f(11, "bold"))
            else:
                T.round_rect(self, bx, by, bx + 17, by + 17, 5, fill="#FFFFFF", outline="#D6D9E4")
            self._hits.append((x[0] - 4, x[0] + w[0], "sel"))
            # 排序
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                seq = str(self.panel.rows and "" or "")
            seq = ex.dws.row_value(self.row, "排序") or ""
            self.create_text(x[1], cy, text=seq, anchor="w", fill=T.T3, font=T.fm(11.5))
            # 图
            ti = x[2] + 2
            if self._thumb is not None:
                self.create_image(ti, cy, image=self._thumb, anchor="w")
            else:
                T.round_rect(self, ti, cy - 21, ti + 42, cy + 21, 8, fill="#F2F3F8", outline="")
                self.create_text(ti + 21, cy, text="❔", fill="#C3C7D2", font=T.f(14))
            # 款号
            kh = self.panel._row_kh.get(self.rid) or "-"
            self.create_text(x[3], cy, text=kh, anchor="w", fill=T.TEXT, font=T.f(12, "bold"))
            # 标题 / 正文
            title = (ex.dws.row_value(self.row, "标题") or "").strip() or "（标题为空）"
            body = (ex.dws.row_value(self.row, "正文") or "").strip()
            maxw = w[4] - 8
            self.create_text(x[4], cy - 9, text=_clip(title, T.f(12, "bold"), maxw), anchor="w",
                             fill=T.TEXT, font=T.f(12, "bold"))
            self.create_text(x[4], cy + 9, text=_clip(body or "（正文为空）", T.f(11.5), maxw),
                             anchor="w", fill=T.T3, font=T.f(11.5))
            # 平台胶囊
            for i, key in enumerate(PLAT_SEL[:2]):
                can, on, why = self.panel.plat_label(self.rid, key)
                label = PLAT_LABEL[key] if can else f"{PLAT_LABEL[key]}（不可）"
                fnt = T.f(10.5)
                pw = T.text_w(label, fnt) + 12 + (10 if can else 0)
                px = x[5 + i]
                if can and on:
                    fill, fg, line = T.PRIMARY_SOFT, T.PRIMARY, T.PRIMARY_LINE
                elif can:
                    fill, fg, line = "#FFFFFF", T.T3, T.LINE
                else:
                    fill, fg, line = "#F6F7FA", "#B9BDC9", "#F0F1F6"
                T.round_rect(self, px, cy - 12, px + pw, cy + 12, 12, fill=fill, outline=line)
                if can:
                    dotx = px + 7
                    self.create_oval(dotx, cy - 3, dotx + 6, cy + 3,
                                     fill=T.PRIMARY if on else "#D6D9E4", outline="")
                    self.create_text(px + 18, cy, text=label, anchor="w", fill=fg, font=fnt)
                else:
                    self.create_text(px + 7, cy, text=label, anchor="w", fill=fg, font=fnt)
                self._hits.append((px - 2, px + pw, f"plat:{key}"))
            # 定时
            raw = (ex.dws.row_value(self.row, "定时发布") or "").replace("T", " ")
            when = raw[5:16] if len(raw) >= 16 else "-"
            self.create_text(x[7], cy, text=when, anchor="w",
                             fill=T.T3 if when != "-" else T.T4, font=T.fm(11))
            # 校验（两行）
            lines = []
            for key in PLAT_SEL[:2]:
                per = self.panel.plans.get(self.rid, {}).get(key) or {}
                if per.get("action") == "run":
                    lines.append((f"{PLAT_LABEL[key]}:✓", True))
                else:
                    lines.append((f"{PLAT_LABEL[key]}:{self.panel._short_why(key, per.get('reason') or '')}",
                                  False))
            # 固定两行（光合 / 抖音 各一行，行距 15），不拼成一行
            vy = cy - 14
            for i, (txt, ok) in enumerate(lines):
                self.create_text(x[8], vy + i * 15, text=_clip(txt, T.f(10.8), w[8] - 8),
                                 anchor="w", fill="#12795A" if ok else T.RED, font=T.f(10.8))
            self.create_line(0, H - 1, W, H - 1, fill=T.LINE2)
        except (tk.TclError, RuntimeError):
            return

    def _click(self, e):
        for x1, x2, action in self._hits:
            if x1 <= e.x <= x2:
                if action == "sel":
                    self.panel.toggle_sel(self.rid)
                elif action.startswith("plat:"):
                    self.panel.toggle_plat(self.rid, action.split(":")[1])
                return
        # 点行其它地方 = 勾选该行
        self.panel.toggle_sel(self.rid)


def _clip(text: str, font, maxw: int) -> str:
    if maxw <= 20:
        return ""
    if T.text_w(text, font) <= maxw:
        return text
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if T.text_w(text[:mid] + "…", font) <= maxw:
            low = mid
        else:
            high = mid - 1
    return text[:low] + "…"


class _ResTable(tk.Frame):
    """执行结果表：款号 / 平台 / 结果 / 说明。"""

    def __init__(self, master, panel: PublishPanel):
        super().__init__(master, bg=T.CARD)
        self.panel = panel
        self.pack(fill="both", expand=True)
        columns = ("款号", "平台", "结果", "说明 / 日志·截图路径")
        self.rows = ttk.Treeview(self, columns=columns, show="headings", height=4)
        scroll = ttk.Scrollbar(self, orient="vertical", command=self.rows.yview)
        self.rows.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.rows.pack(fill="both", expand=True)
        for col, width in zip(columns, (96, 56, 68, 220)):
            self.rows.heading(col, text=col, anchor="w")
            self.rows.column(col, width=width, stretch=col == columns[-1])
        self.rows.tag_configure("成功", foreground=T.GREEN)
        self.rows.tag_configure("失败", foreground=T.RED)
        self.rows.tag_configure("审核未通过", foreground=T.RED)
        self.rows.tag_configure("作品ID冲突·未覆盖·需人工核对", foreground=T.RED)
        self.rows.tag_configure("已暂停", foreground=T.RED)
        self.rows.tag_configure("需人工核对", foreground="#D97706")
        self.rows.tag_configure("预写待清理·网络失败", foreground="#D97706")
        self.rows.tag_configure("待自动重试", foreground="#D97706")
        self.rows.tag_configure("已发布·待补录", foreground="#D97706")
        self.rows.tag_configure("待核对", foreground="#D97706")
        self._key_to_iid: dict[object, str] = {}

    def clear(self) -> None:
        self.rows.delete(*self.rows.get_children())
        self._key_to_iid.clear()

    def add(self, values: tuple) -> None:
        self.rows.insert("", "end", values=values, tags=(values[2],))

    def upsert(self, key: object, values: tuple) -> None:
        iid = self._key_to_iid.get(key)
        if iid and self.rows.exists(iid):
            self.rows.item(iid, values=values, tags=(values[2],))
            return
        iid = self.rows.insert("", "end", values=values, tags=(values[2],))
        self._key_to_iid[key] = iid
