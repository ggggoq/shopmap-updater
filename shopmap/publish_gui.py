# -*- coding: utf-8 -*-
"""第 6 步 · 核对发布内容；第 7 步 · 发布执行（共用一套 9 列清单与勾选状态）。"""
from __future__ import annotations

import contextlib
import io
import queue
import time
import tkinter as tk
from tkinter import ttk

from . import batchlog
from . import diag
from . import env_check
from . import theme as T
from . import thumbs
from . import ui_mode as ui
from .publish import executor as ex
from .publish import platpref
from .publish.platforms import PLATFORM_ORDER
from .settings import DISABLED_PLATFORMS
from .lifecycle import checkpoint, stopping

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

    def add(self, values: tuple) -> str:
        iid = f"r{len(self.order) + 1}"
        self.order.append(iid)
        self.vals[iid] = values
        return iid

    def clear(self) -> None:
        self.order, self.vals = [], {}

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

    def __init__(self, app) -> None:
        self.app = app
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
        T.Btn(act, "↻ 读取主表待发布行", self._load_rows).pack(side="left", padx=(0, 8))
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
        T.Btn(act, "↻ 读取主表待发布行", self._load_rows).pack(side="left", padx=(0, 8))
        T.Btn(act, "全选行", lambda: self._set_all_rows(True)).pack(side="left", padx=(0, 8))
        T.Btn(act, "全不选", lambda: self._set_all_rows(False)).pack(side="left", padx=(0, 8))
        self.btn_run = T.Btn(act, "发布选中的 →", self._start, kind="accent")
        self.btn_run.pack(side="left")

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

        self.app.workers.start(work, name="读取待发布记录")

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

    def _go(self, picked, dry: bool, commit: bool) -> None:
        if self.app.workers.stop.is_set():
            return
        from . import runlog
        runlog.start_batch("发布执行", {"条数": len(picked), "演练模式": dry, "写回表格": commit})
        self.res_table.clear()
        self.rtree.clear()
        self.res_hint.configure(text="0 行已执行")
        self.log_state.configure(text="执行中…")
        self._set_pct(0)
        self.running = True
        self.btn_run.state(["disabled"])
        self.app.status("正在发布…", 0)
        self.app.workers.start(self._worker, (picked, dry, commit), name="发布与结果回写")

    def _worker(self, picked, dry: bool, commit: bool) -> None:
        tee = _Tee(self.q)
        try:
            self._run_rows(picked, dry, commit, tee)
        except Exception as exc:  # noqa: BLE001
            self.q.put(("log", f"❌ {type(exc).__name__}: {exc}"))
            self.q.put(("error", exc))
        finally:
            self.q.put(("stopped" if stopping() else "done", len(picked)))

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
                    kh, plat, ok, note, shot = payload  # type: ignore[misc]
                    self.res_table.add((kh, plat, ok, note + ("  |  " + shot if shot else "")))
                    self.rtree.add((kh, plat, ok, note + ("  |  " + shot if shot else "")))
                    self.res_hint.configure(text=f"{len(self.rtree.order)} 行已执行")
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
                elif kind == "stopped":
                    self.running = False
                    if not self.app.workers.stop.is_set():
                        self.btn_run.state(["!disabled"])
                        self.log_state.configure(text="后台任务已中断，部分操作结果待核对（请勿盲目重复提交）")
                        self.app.status_done("后台任务已中断，请核对结果")
                    else:
                        self.log_state.configure(text="已安全停止，后续任务未启动")
                elif kind == "done":
                    n = payload if isinstance(payload, int) else 0
                    self.running = False
                    self.btn_run.state(["!disabled"])
                    self._set_pct(100)
                    self.log_state.configure(text="完成")
                    self.app.status_done("发布完成")
                    self.app.mark_done(7)
                    if hasattr(self.app, "notify_publish_finished"):
                        self.app.notify_publish_finished()
                elif kind == "error":
                    self.running = False
                    self.btn_run.state(["!disabled"])
                    self.log_state.configure(text="失败")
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

    def clear(self) -> None:
        self.rows.delete(*self.rows.get_children())

    def add(self, values: tuple) -> None:
        self.rows.insert("", "end", values=values, tags=(values[2],))
