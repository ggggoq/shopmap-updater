# -*- coding: utf-8 -*-
"""第 5 步 · 检查内容标题 & 正文（图片列 124×165 + 可改的标题/正文 + 高清大图）。"""
from __future__ import annotations

from dataclasses import replace as _dc_replace
import os
import tkinter as tk
from tkinter import ttk

from . import batchlog
from . import content_review
from . import diag
from . import theme as T
from . import thumbs
from . import ui_mode as ui
from .retry_monitor import (
    MonitorHub,
    MonitorSnapshot,
    MonitorStopped,
    get_hub,
    make_subtask_status_forwarder,
)

_MONITOR_BUSY_MSG = "当前有自动监控任务正在运行，请等待完成或先点击顶部「停止监控」后再操作。"


class ReviewStep:
    COLS = [("图片", 124), ("排序 / 款号 / 定时", 138), ("标题（可改）", 0)]

    def __init__(self, app, *, monitor_hub: MonitorHub | None = None) -> None:
        self.app = app
        self.monitor_hub: MonitorHub = (
            monitor_hub
            if monitor_hub is not None
            else (getattr(app, "monitor_hub", None) or get_hub())
        )
        self._retry_backoff_delays: tuple[float, ...] | None = None
        self._rows: list[dict] = []
        self._widgets: list[dict] = []
        self._day_rows = []
        self._covers = {}
        self._cover_tried = set()
        self._view_job = None
        self._drafts = {}
        self._loading = False
        self._loaded_once = False
        self.saving = False

        self.card = T.Card(app.stage, pad=0, shadow=False)
        head, act = T.panel_head(
            self.card.body, "第 5 步", "检查内容标题 & 正文",
            "这里就是会发出去的原话。改完点【保存修改】写回钉钉表格（只写改过的行）")
        T.Btn(act, "重新读取", self.reload, kind="ghost").pack(side="left", padx=(0, 8))
        self.count_chip = T.Chip(act, "未改动", kind="plain")
        self.count_chip.pack(side="left", padx=(0, 8))
        self.btn_save = T.Btn(act, "保存修改 →", self.save, kind="primary")
        self.btn_save.pack(side="left")

        bar = tk.Frame(self.card.body, bg="#FCFCFE", height=42)
        bar.pack(fill="x")
        bar.pack_propagate(False)
        tk.Label(bar, text="标题 & 正文", bg="#FCFCFE", fg=T.TEXT, font=T.f(12.5, "bold")
                 ).pack(side="left", padx=(14, 0))
        self.rows_chip = tk.Label(bar, text="0 行 · 只显示有文案的行", bg="#FCFCFE",
                                  fg=T.T4, font=T.f(11.5))
        self.rows_chip.pack(side="left", padx=(10, 0))
        self.day_box = ttk.Combobox(bar, state="readonly", width=19)
        self.day_box.pack(side="left", padx=8)
        self.day_box.bind("<<ComboboxSelected>>", lambda _: self._display_day())
        tk.Label(bar, text="标题建议 ≤30 字 · 正文（含话题）≤1000 字 · 点图片看高清大图",
                 bg="#FCFCFE", fg=T.T4, font=T.f(11.5)).pack(side="right", padx=(0, 14))
        tk.Frame(self.card.body, bg=T.LINE2, height=1).pack(fill="x")

        self.head = T.ListHead(self.card.body, [(t, w) for t, w in self.COLS], h=30,
                               padx=16, gap=14)
        self.head.pack(fill="x", padx=(14, 23), pady=(4, 0))
        self.rows = T.VScroll(self.card.body, bg=T.CARD)
        self.rows.pack(fill="both", expand=True, padx=14, pady=(6, 14))
        self.rows.canvas.configure(yscrollcommand=self._queue_view)
        self._empty("正在读取主表…")

        # 兼容：日志（界面不显示）
        self.log = T.LogBox(self.card.body, h=40)

    # ---------- 过滤 ----------
    def _filter(self, rows: list[dict]) -> tuple[list[dict], int]:
        """只留「本批刚写入 + 还没发布过」的行。

        批次记录来自上一次【写入表格】（batchlog）；没有记录时退回
        「有定时且没作品id」，总之不把历史已发布的行摆上来。
        """
        ids = batchlog.ids()
        self._batch_mode = bool(ids)
        fresh = set(ids)
        out = []
        dropped_pub = 0
        for it in rows:
            if (it.get("作品id") or "").strip() or (it.get("抖音作品id") or "").strip():
                dropped_pub += 1
                continue
            if self._batch_mode:
                if it.get("recordId") not in fresh:
                    continue
            elif not (it.get("定时") or "").strip():
                continue
            out.append(it)
        return out, dropped_pub

    # ---------- 空态 ----------
    def _cancel_view_job(self) -> None:
        job = getattr(self, "_view_job", None)
        self._view_job = None
        if job is not None and T._alive(getattr(self, "rows", None)):
            try:
                self.rows.after_cancel(job)
            except Exception:
                pass

    def _empty(self, text: str) -> None:
        self._cancel_view_job()
        self._day_rows = []
        widgets = getattr(self, "_widgets", None)
        if widgets:
            for w in list(widgets):
                self._remove_editor(w)
            widgets.clear()
        if not T._alive(getattr(self, "rows", None)):
            return
        self.rows.inner.configure(height=1)
        for w in self.rows.inner.winfo_children():
            w.destroy()
        tk.Label(self.rows.inner, text=text, bg=T.CARD, fg=T.T4, font=T.f(12.5)
                 ).pack(pady=40)

    def on_show(self) -> None:
        if not self._loaded_once:
            self.reload()

    # ---------- 数据 ----------
    def reload(self) -> None:
        if self._loading:
            return
        self._loading = True
        for w in self._widgets:
            self._remove_editor(w)
        self._widgets.clear()
        self._empty("正在读取主表标题/正文…")
        self.count_chip.set("读取中…", "plain")
        self.app.status("读取主表标题/正文…")

        def work():
            from .lifecycle import WorkStopped
            try:
                rows, err = content_review.load(), None
            except WorkStopped:
                if not self.app.workers.stop.is_set():
                    err = RuntimeError("后台任务已中断，部分操作结果待核对（请勿盲目重复提交）")
                    self.app._ui(lambda e=err: self._render_loaded(None, e))
                raise
            except Exception as exc:  # noqa: BLE001
                rows, err = None, exc
            self.app._ui(lambda: self._render_loaded(rows, err))

        self.app.workers.start(work, name="读取待检查内容")

    def _render_loaded(self, rows, err) -> None:
        self._loading = False
        if not (T._alive(getattr(self, "rows", None)) and T._alive(getattr(self, "day_box", None))):
            return
        if err is not None:
            self.app.status_done("读表失败")
            self._empty(f"读表失败：{err}\n{diag.report_hint('读取待审文案', err)}")
            self.count_chip.set("读表失败", "bad")
            return
        self._rows, self._skipped = self._filter(rows or [])
        self._day_map = batchlog.day_labels()
        days = list(dict.fromkeys(self._day_map.values())) or ["本批全部"]
        self.day_box.configure(values=days)
        self.day_box.current(0)
        self._drafts.clear()
        self._loaded_once = True
        for w in self._widgets:
            self._remove_editor(w)
        self._widgets.clear()
        for w in self.rows.inner.winfo_children():
            w.destroy()
        if not self._rows:
            if self._skipped:
                self._empty(f"本批 {self._skipped} 行都已经发布过了，没有要检查的内容。\n"
                            "回第 3 步重新扫描、写入一批。")
            else:
                self._empty("主表里没有本批待检查的行（先在第 3、4 步扫描并写入表格）。")
            self.rows_chip.configure(text="0 行 · 只显示有文案的行")
            self.app.status_done("没有待检查的行")
            return
        self._display_day()
        note = "只显示刚写入的行" if self._batch_mode else "只显示未发布的行"
        extra = f"（已发布 {self._skipped} 行不显示）" if self._skipped else ""
        self.rows_chip.configure(text=f"{len(self._rows)} 行 · {note}{extra}")
        self.rows.reset()
        self.count_chip.set("未改动", "plain")
        self.app.status_done(f"读到 {len(self._rows)} 行")

    def _display_day(self):
        self._cancel_view_job()
        if not (T._alive(getattr(self, "rows", None)) and T._alive(getattr(self, "day_box", None))):
            return
        for w in self._widgets:
            self._drafts[w["item"]["recordId"]] = (
                w["title_var"].get(), w["body"].get("1.0","end-1c"), w["topic"].get())
            self._remove_editor(w)
        for w in self.rows.inner.winfo_children():
            w.destroy()
        self._widgets.clear()
        day = self.day_box.get()
        self._day_rows = [it for it in self._rows if self._day_map.get(it["recordId"], "本批全部") == day]
        self.rows.inner.configure(height=max(1, len(self._day_rows) * 196))
        self.rows.reset()
        self._render_view()
        self.count_chip.set("有改动，未保存" if self._changed() else "未改动", "plain")
        self._prefetch()

    def _queue_view(self, *_):
        if not T._alive(getattr(self, "rows", None)):
            return
        if self._view_job is None:
            try:
                self._view_job = self.rows.after_idle(self._scroll_view)
            except (tk.TclError, RuntimeError):
                self._view_job = None

    def _scroll_view(self):
        self._view_job = None
        self._render_view()

    def _render_view(self):
        rows = getattr(self, "rows", None)
        cv = getattr(rows, "canvas", None)
        if not (T._alive(rows) and T._alive(cv)):
            return
        try:
            first = max(0, int(cv.canvasy(0))//196 - 1)
            stop = min(len(self._day_rows), int(cv.canvasy(cv.winfo_height()))//196 + 2)
            kept = []
            for w in self._widgets:
                if first <= w["index"] < stop:
                    kept.append(w)
                else:
                    self._drafts[w["item"]["recordId"]] = (
                        w["title_var"].get(), w["body"].get("1.0","end-1c"), w["topic"].get())
                    self._remove_editor(w)
            self._widgets = kept
            drawn = {w["index"] for w in kept}
            for idx in range(first, stop):
                if idx not in drawn:
                    self._add_row(self._day_rows[idx], idx)
            self._widgets.sort(key=lambda r:r["index"])
        except (tk.TclError, RuntimeError):
            return

    @staticmethod
    def _remove_editor(editor):
        # StringVar 的 Tcl 回调属于解释器，而非 Entry；滚出视口时也需解绑并显式释放 PhotoImage/StringVar。
        for var, trace in editor.pop("traces", ()):
            try:
                var.trace_remove("write", trace)
            except Exception:
                pass
        frame = editor.pop("frame", None)
        if frame is not None:
            try:
                frame.destroy()
            except Exception:
                pass
        editor.pop("photo", None)
        editor.pop("title_var", None)
        editor.pop("topic", None)
        editor.pop("body", None)
        editor.pop("cnt", None)
        editor.pop("img", None)
        editor.clear()

    def _prefetch(self) -> None:
        kuanhaos = []
        videos = {}
        for r in self._day_rows:
            kh = (r.get("款号") or "").strip().upper()
            if not kh or kh in self._covers:
                continue
            kuanhaos.append(kh)
            if r.get("视频") and kh not in videos:
                videos[kh] = r["视频"]
        if not kuanhaos:
            return

        def work():
            try:
                m = thumbs.prepare_cover(kuanhaos, 124, 165, videos=videos)
            except Exception:
                return
            self.app._ui(lambda: self._apply_images(m))

        self.app.workers.start(work, name="准备内容预览图")

    def _apply_images(self, mapping: dict) -> None:
        self._cover_tried.update(k for k in mapping if k)
        self._covers.update({k: v for k, v in mapping.items() if v})
        for rec in self._widgets:
            self._show_cover(rec)

    def _show_cover(self, rec):
        kh = (rec["item"].get("款号") or "").strip().upper()
        path = self._covers.get(kh)
        if not path:
            if kh in self._cover_tried and not rec.get("photo"):
                cell = rec["img"]
                cell.itemconfigure("ph", text="暂无图片")
            return
        if rec.get("photo"):
            return
        try:
            img = tk.PhotoImage(file=str(path))
        except tk.TclError:
            return
        rec["photo"] = img
        cell = rec["img"]
        cell.delete("ph")
        cell.tag_lower(cell.create_image(0, 0, image=img, anchor="nw"))

    # ---------- 行 ----------
    def _add_row(self, it: dict, index: int) -> None:
        frame = tk.Frame(self.rows.inner, bg=T.CARD)
        frame.place(x=0, y=index*196, relwidth=1, height=196)
        # 左：图片
        img = tk.Canvas(frame, width=124, height=165, bg="#F2F3F8", highlightthickness=0,
                        bd=0, cursor="hand2")
        img.pack(side="left", padx=(16, 0), pady=12)
        img.create_text(62, 82, text="加载中", fill="#B9BDC9", font=T.f(11), tags=("ph",))
        img.create_text(8, 14, text="1/1", fill="#FFFFFF", font=T.f(10), anchor="w",
                        tags=("idx",))
        img.create_rectangle(4, 6, 32, 22, fill="#11131C", outline="", tags=("idxbg",))
        img.tag_raise("idx")
        img.create_rectangle(56, 143, 118, 159, fill="#11131C", outline="", tags=("zbg",))
        img.create_text(87, 151, text="🔍 高清大图", fill="#FFFFFF", font=T.f(10),
                        tags=("zoom",))

        # 中：排序 / 款号 / 定时
        mid = tk.Frame(frame, bg=T.CARD, width=138, height=120)
        mid.pack(side="left", padx=(14, 0), pady=12, anchor="n")
        mid.pack_propagate(False)
        tk.Label(mid, text=f"#{it.get('排序') or '-'}  {it.get('款号') or '-'}", bg=T.CARD,
                 fg=T.TEXT, font=T.f(12.5, "bold"), anchor="w").pack(fill="x")
        tk.Label(mid, text=it.get("定时") or "未排期", bg=T.CARD, fg=T.T4,
                 font=T.f(11.5), anchor="w").pack(fill="x", pady=(3, 0))
        tk.Label(mid, text="标题 / 正文 / 话题", bg=T.CARD, fg=T.T3, font=T.f(11),
                 anchor="w").pack(fill="x", pady=(6, 0))

        # 右：标题 + 正文 + 计数 + 话题
        right = tk.Frame(frame, bg=T.CARD)
        right.pack(side="left", fill="both", expand=True, padx=(14, 16), pady=12)
        t, b, tags = self._drafts.get(it["recordId"], (it.get("标题",""), it.get("正文",""), it.get("话题","")))
        title_var = tk.StringVar(value=t)
        ent = tk.Entry(right, textvariable=title_var, relief="flat", bg=T.CARD,
                       fg=T.TEXT, font=T.f(12.5), highlightthickness=1,
                       highlightbackground=T.LINE, highlightcolor=T.PRIMARY_LINE,
                       insertbackground=T.TEXT)
        ent.pack(fill="x", ipady=6)
        body = tk.Text(right, height=3, wrap="word", relief="flat", bg=T.CARD, fg=T.TEXT,
                       font=T.f(12.5), highlightthickness=1, highlightbackground=T.LINE,
                       highlightcolor=T.PRIMARY_LINE, insertbackground=T.TEXT,
                       padx=9, pady=7)
        body.insert("1.0", b)
        body.pack(fill="x", pady=(6, 0))

        meta = tk.Frame(right, bg=T.CARD)
        meta.pack(fill="x", pady=(6, 0))
        cnt = tk.Label(meta, text="", bg=T.CARD, fg=T.T4, font=T.f(11.8))
        cnt.pack(side="left")
        topic = tk.StringVar(value=tags)
        tk.Label(meta, text="话题：", bg=T.CARD).pack(side="left", padx=(12,0))
        ttk.Entry(meta, textvariable=topic).pack(side="left", fill="x", expand=True)

        rec = {"index": index, "frame": frame, "item": it, "title_var": title_var, "body": body,
               "cnt": cnt, "img": img, "topic": topic}
        self._widgets.append(rec)
        img.bind("<Button-1>", lambda e: self._lightbox(index))
        self._show_cover(rec)

        def refresh(_e=None, r=rec, *, edited=True):
            t = r["title_var"].get()
            b = r["body"].get("1.0", "end-1c")
            over = len(t) > content_review.TMALL_TITLE_MAX or len(b) > content_review.TMALL_DESC_MAX
            r["cnt"].configure(text=f"标题 {len(t)} 字 · 正文 {len(b)} 字"
                                    + ("  （超过 30 字）" if len(t) > 30 else ""),
                               fg=T.RED if over else T.T4)
            if edited:
                self.count_chip.set("有改动，未保存", "warn")
                self.btn_save.set_text("保存修改 →")
                self.btn_save.set_command(self.save)

        rec["traces"] = [(var, var.trace_add("write", lambda *_: refresh())) for var in (title_var, topic)]
        body.edit_modified(False)
        def body_changed(_event):
            if body.edit_modified():
                body.edit_modified(False)
                refresh()
        body.bind("<<Modified>>", body_changed)
        refresh(edited=False)
        tk.Frame(frame, bg=T.LINE2, height=1).place(x=0, rely=1, y=-1, relwidth=1)

    # ---------- 保存 ----------
    def _changed(self) -> list[dict]:
        out = []
        drafts = dict(self._drafts)
        for r in self._widgets:
            drafts[r["item"]["recordId"]] = (r["title_var"].get(), r["body"].get("1.0","end-1c"), r["topic"].get())
        for it in self._rows:
            values = drafts.get(it["recordId"])
            if values is None:
                continue
            t, b, tags = (s.strip() for s in values)
            if (t,b,tags) != (it.get("标题",""),it.get("正文",""),it.get("话题","")):
                change = {"recordId": it["recordId"], "标题": t, "正文": b, "_kw": it.get("款号")}
                if tags != it.get("话题",""):
                    change["话题"] = tags
                out.append(change)
        return out

    def _get_monitor_hub(self) -> MonitorHub:
        hub = getattr(self, "monitor_hub", None)
        if hub is not None:
            return hub
        app = getattr(self, "app", None)
        return getattr(app, "monitor_hub", None) or get_hub()

    def save(self) -> None:
        if self.saving or not self.btn_save._enabled:
            return
        items = self._changed()
        if not items:
            # 没改动也放行：按钮直接变「下一步」，不拦着用户往下走
            self.count_chip.set("没有改动", "green")
            self.btn_save.set_text("下一步 →")
            self.btn_save.set_command(lambda: self.app.after_step(5, 6))
            self.app.toast("文案没有改动，直接下一步")
            return
        empty = [i for i in items if not i["标题"]]
        if empty:
            ui.warn(self, "标题空了", "这些行的标题被清空了，标题不能为空：\n"
                    + "、".join(i["_kw"] or i["recordId"] for i in empty[:6]))
            return
        hub = ReviewStep._get_monitor_hub(self)
        handle = hub.acquire_exclusive("review_save", "文案修改保存钉钉", total_count=len(items))
        if handle is None:
            ui.warn(self, "已有任务正在监控运行", _MONITOR_BUSY_MSG)
            return

        started = False
        worker_entered = False
        try:
            self.btn_save.state(["disabled"])
            self.count_chip.set(f"正在写回 {len(items)} 行…", "plain")
            self.saving = True
            self.app.status(f"写回 {len(items)} 行到钉钉表格…")

            def work():
                nonlocal worker_entered
                worker_entered = True
                from .lifecycle import WorkStopped
                workers = getattr(getattr(self, "app", None), "workers", None)
                global_stop = getattr(workers, "stop", None)
                last_round = 1
                final_phase = "done"
                final_reason = "文案修改已保存"
                dispatched_ui = False
                sub_forward = make_subtask_status_forwarder(hub, handle, title_prefix="保存文案")

                def _forward_status(snap: MonitorSnapshot) -> None:
                    nonlocal last_round
                    last_round = max(last_round, snap.round_no)
                    sub_forward(snap)

                retry_kw: dict = {}
                delays = getattr(self, "_retry_backoff_delays", None)
                if delays:
                    retry_kw["backoff_delays"] = tuple(delays)

                try:
                    res = content_review.save_with_retry(
                        items,
                        cancel_event=handle.cancel_event,
                        global_stop=global_stop,
                        retry_now_event=handle.retry_now_event,
                        on_status=_forward_status,
                        **retry_kw,
                    )
                    err = None
                    final_phase = "done"
                    final_reason = f"已写入 {res.get('written', 0)} 行"
                    dispatched_ui = True
                    self.app._ui(lambda r=res: self._after_save(r, None, items))
                except MonitorStopped:
                    final_phase = "stopped"
                    final_reason = "已停止文案保存监控"
                    dispatched_ui = True
                    self.app._ui(lambda: self._after_save(None, None, items, stopped=True))
                except WorkStopped:
                    final_phase = "stopped"
                    final_reason = "文案保存已中断"
                    if not (global_stop is not None and global_stop.is_set()):
                        err = RuntimeError("后台任务已中断，部分操作结果待核对（请勿盲目重复提交）")
                        dispatched_ui = True
                        self.app._ui(lambda e=err: self._after_save(None, e, items))
                    raise
                except Exception as exc:  # noqa: BLE001
                    final_phase = "failed"
                    final_reason = str(exc)
                    dispatched_ui = True
                    self.app._ui(lambda e=exc: self._after_save(None, e, items))
                finally:
                    hub.finish(
                        handle.task_id,
                        MonitorSnapshot(
                            task_id=handle.task_id,
                            kind="review_save",
                            title="文案修改保存钉钉",
                            phase=final_phase,
                            round_no=last_round,
                            done_count=len(items) if final_phase == "done" else 0,
                            total_count=len(items),
                            reason=final_reason,
                            active=False,
                            can_retry_now=False,
                            can_stop=False,
                        ),
                    )
                    if not dispatched_ui:
                        self.saving = False

            thread = self.app.workers.start(work, name="保存标题正文")
            if thread is not None or worker_entered:
                started = True
        except Exception as exc:  # noqa: BLE001
            ui.error(self, "写回失败", diag.body(exc, "启动文案保存失败"))
        finally:
            if not started:
                hub.finish(
                    handle.task_id,
                    MonitorSnapshot(
                        task_id=handle.task_id,
                        kind="review_save",
                        title="文案修改保存钉钉",
                        phase="stopped",
                        round_no=1,
                        reason="保存未启动",
                        active=False,
                        can_retry_now=False,
                        can_stop=False,
                    ),
                )
                self.saving = False
                try:
                    self.btn_save.state(["!disabled"])
                except Exception:
                    pass
                try:
                    self.count_chip.set("未启动", "warn")
                except Exception:
                    pass
                self.app.status_done("保存未启动")

    def _after_save(self, res, err, items, *, stopped: bool = False) -> None:
        self.saving = False
        self.btn_save.state(["!disabled"])
        if stopped:
            self.app.status_done("已停止保存监控")
            self.count_chip.set("已停止保存监控", "warn")
            self.btn_save.set_text("保存修改 →")
            self.btn_save.set_command(self.save)
            return
        if err is not None:
            self.app.status_done("写回失败")
            self.count_chip.set("写回失败", "bad")
            ui.error(self, "写回失败", diag.body(err, "写回失败"))
            return
        by_rid = {i["recordId"]: i for i in items}
        for it in self._rows:
            new = by_rid.get(it["recordId"])
            if new:
                it["标题"], it["正文"] = new["标题"], new["正文"]
                if "话题" in new:
                    it["话题"] = new["话题"]
        if self._changed():
            self.count_chip.set("仍有新改动，未保存", "warn")
            self.btn_save.set_text("保存修改 →")
            self.btn_save.set_command(self.save)
        else:
            self.count_chip.set("已保存", "green")
            self.btn_save.set_text("下一步 →")
            self.btn_save.set_command(lambda: self.app.after_step(5, 6))
        self.app.status_done(f"已写入 {res.get('written', 0)} 行")

    # ---------- 高清大图 ----------
    def _lightbox(self, i: int) -> None:
        if not self._day_rows:
            return
        i = max(0, min(i, len(self._day_rows) - 1))
        it = self._day_rows[i]
        LightBox(self.app, self, i, it)


class LightBox(tk.Toplevel):
    """黑底高清大图：640×853，可上一张 / 下一张。"""

    def __init__(self, app, step: ReviewStep, idx: int, it: dict):
        super().__init__(app)
        self.app, self.step, self.idx, self.it = app, step, idx, it
        self.overrideredirect(True)
        self.configure(bg="#0E1015")
        try:
            self.attributes("-alpha", 0.99)
        except Exception:
            pass
        self.mask = T.Mask(app)

        w, h = 640, 740
        root = app
        x = root.winfo_rootx() + (root.winfo_width() - w) // 2
        y = root.winfo_rooty() + (root.winfo_height() - h) // 2
        self.geometry(f"{w}x{h}+{max(0, x)}+{max(0, y)}")

        head = tk.Frame(self, bg="#14161C", height=52)
        head.pack(fill="x")
        head.pack_propagate(False)
        tk.Label(head, text="高清大图", bg="#14161C", fg="#FFFFFF", font=T.f(15.5, "bold")
                 ).pack(side="left", padx=(18, 0))
        tk.Label(head, text=f"{it.get('款号') or ''} · 主图 1/1 · 1080 × 1440",
                 bg="#14161C", fg="#8A90A2", font=T.f(11.5)).pack(side="left", padx=(10, 0))
        x_btn = tk.Label(head, text="✕", bg="#22242C", fg="#FFFFFF", font=T.f(13),
                         width=3, pady=4, cursor="hand2")
        x_btn.pack(side="right", padx=(0, 12))
        x_btn.bind("<Button-1>", lambda e: self.close())

        area = tk.Frame(self, bg="#0E1015")
        area.pack(fill="both", expand=True)
        path = thumbs.cover(it.get("款号", ""), 520, 620, video_path=it.get("视频"))
        if path and path.is_file():
            try:
                self._img = tk.PhotoImage(file=str(path))
                tk.Label(area, image=self._img, bg="#0E1015", bd=0).pack(pady=10)
            except Exception:
                tk.Label(area, text="图片打不开", bg="#0E1015", fg="#8A90A2").pack(pady=60)
        else:
            tk.Label(area, text="这个款号没有主图", bg="#0E1015", fg="#8A90A2",
                     font=T.f(13)).pack(pady=80)

        foot = tk.Frame(self, bg="#14161C", height=54)
        foot.pack(fill="x", side="bottom")
        foot.pack_propagate(False)
        inner = tk.Frame(foot, bg="#14161C")
        inner.pack(fill="x", padx=16, pady=10)
        tk.Label(inner, text=f"第 {idx + 1} / {len(step._day_rows)} 个商品 · 可左右切换",
                 bg="#14161C", fg="#8A90A2", font=T.f(11.5)).pack(side="left")
        T.Btn(inner, "关闭", self.close, bg="#14161C").pack(side="right")
        T.Btn(inner, "下一张 ›", lambda: self._go(1), bg="#14161C"
              ).pack(side="right", padx=(0, 8))
        T.Btn(inner, "‹ 上一张", lambda: self._go(-1), bg="#14161C"
              ).pack(side="right", padx=(0, 8))
        try:
            self.grab_set()
        except Exception:
            pass

    def _go(self, d: int) -> None:
        step = self.step
        idx = self.idx
        self.close()
        if step is not None and step._day_rows:
            n = len(step._day_rows)
            step._lightbox((idx + d) % n)

    def close(self) -> None:
        try:
            self.grab_release()
        except Exception:
            pass
        try:
            self.withdraw()
        except Exception:
            pass
        try:
            T.Modal._detach_descendants(self)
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
        self._img = None
        self.app = None
        self.step = None
        self.it = None
