# -*- coding: utf-8 -*-
"""第 2 步 · 更新商品对照表（抓抖店目录 + 读淘宝源表 → 增量维护「商品对应表」）。"""
from __future__ import annotations

from dataclasses import replace as _dc_replace
import json
import os
import queue
import tkinter as tk
from pathlib import Path
from tkinter import filedialog

from . import diag
from . import theme as T
from . import ui_mode as ui
from .retry_monitor import (
    MonitorHandle,
    MonitorHub,
    MonitorSnapshot,
    MonitorStopped,
    get_hub,
    make_subtask_status_forwarder,
)
from .settings import DEFAULT_TAOBAO_XLSX, app_dir, log_dir, work_dir

_MONITOR_BUSY_MSG = "当前有自动监控任务正在运行，请等待完成或先点击顶部「停止监控」后再操作。"

STATE_FILE = work_dir() / "updater_state.json"
MAP_TABLE_URL = ("https://alidocs.dingtalk.com/i/nodes/2Amq4vjg89ya0wz4TYp29R5483kdP0wQ"
                 "?iframeQuery=entrance%3Ddata%26sheetId%3DogdbxPX")
TAOBAO_SOURCE_HINT = (
    "淘宝源表必含两列表头：「商品ID」「商家编码」（= 货号），按表头名自动识别；"
    "其余列（链接、类目、主图、标题等）可留空或省略。\n"
    "入表规则：淘宝源表全部商品均会入表，抖店有对应会自动填入抖音商品ID，"
    "暂无对应则抖音列留空待补充（后续抖店上架后再更新自动补齐）。"
)


def _load_state() -> dict:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(st: dict) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


class MapStep:
    """第 2 步卡片（自绘）。"""

    def __init__(self, app, *, monitor_hub: MonitorHub | None = None) -> None:
        self.app = app
        self.monitor_hub: MonitorHub = (
            monitor_hub
            if monitor_hub is not None
            else (getattr(app, "monitor_hub", None) or get_hub())
        )
        self._retry_backoff_delays: tuple[float, ...] | None = None
        self._create_cooldown_sec: float | None = None
        self.q: "queue.Queue[tuple[str, object]]" = queue.Queue()
        self.state = _load_state()
        self.running = False

        self.taobao_var = tk.StringVar(value=self.state.get("taobao") or DEFAULT_TAOBAO_XLSX)
        self.dry_var = tk.BooleanVar(value=False)

        self.card = T.Card(app.stage, pad=0, shadow=False)
        head, act = T.panel_head(self.card.body, "第 2 步", "更新商品对照表",
                                 "淘宝全量入表，抖店有则自动填抖音ID，暂无则留空待补充")
        T.Btn(act, "跳过这一步（只发光合不需要）", self._skip).pack(side="left", padx=(0, 8))
        self.btn_run = T.Btn(act, "开始更新 →", self._start, kind="primary")
        self.btn_run.pack(side="left")

        body = tk.Frame(self.card.body, bg=T.CARD)
        body.pack(fill="both", expand=True)

        # 1) 淘宝源表
        sec = tk.Frame(body, bg=T.CARD)
        sec.pack(fill="x", padx=16, pady=(14, 0))
        tk.Label(sec, text="淘宝源表", bg=T.CARD, fg=T.T4, font=T.f(11.5),
                 anchor="w").pack(fill="x", pady=(0, 6))
        path = tk.Frame(sec, bg=T.CARD)
        path.pack(fill="x")
        self.entry = tk.Entry(path, textvariable=self.taobao_var, relief="flat",
                              bg="#FCFCFE", fg=T.T2, font=T.f(12.5),
                              highlightthickness=1, highlightbackground=T.LINE,
                              highlightcolor=T.PRIMARY_LINE, insertbackground=T.TEXT)
        self.entry.pack(side="left", fill="x", expand=True, ipady=4)
        T.Btn(path, "选择文件…", self._pick_xlsx).pack(side="left", padx=(8, 0))
        tk.Label(sec, text=TAOBAO_SOURCE_HINT,
                 bg=T.CARD, fg=T.T4, font=T.f(11.5), anchor="w", justify="left").pack(fill="x", pady=(7, 0))

        # 2) 操作行
        sec2 = tk.Frame(body, bg=T.CARD)
        sec2.pack(fill="x", padx=16, pady=(14, 0))
        T.Btn(sec2, "打开对照表", self._open_map).pack(side="left")
        self.chk_dry = T.Check(sec2, "演练模式（只算不写表）", value=self.dry_var.get(),
                               command=self._toggle_dry)
        self.chk_dry.pack(side="left", padx=(12, 0))
        self.dry_var.trace_add("write", lambda *_: self.chk_dry.set(bool(self.dry_var.get())))
        tk.Label(sec2, text="抖店登录 / 浏览器 统一在首页①里弄", bg=T.CARD, fg=T.T4,
                 font=T.f(11.5)).pack(side="left", padx=(12, 0))

        # 3) 结果四联卡
        res = tk.Frame(body, bg=T.CARD)
        res.pack(fill="x", padx=16, pady=(14, 0))
        self._cells = []
        for i, (name, sub, plus) in enumerate((
                ("淘宝源表 — 行", "已读到，含商家编码", False),
                ("现有对应表 — 行", "钉钉表格", False),
                ("抖店商品 — 个", "已抓到目录", False),
                ("本次新增 — 行", "待写入", True))):
            cell = tk.Frame(res, bg="#FCFCFE", highlightthickness=1,
                            highlightbackground=T.LINE, bd=0)
            cell.pack(side="left", fill="x", expand=True,
                      padx=(0, 10) if i < 3 else (0, 0))
            inner = tk.Frame(cell, bg="#FCFCFE")
            inner.pack(fill="x", padx=13, pady=12)
            ic = tk.Canvas(inner, width=22, height=22, bg="#FCFCFE", highlightthickness=0,
                           bd=0)
            ic.pack(side="left", padx=(0, 10))
            ic.create_oval(0, 0, 22, 22, fill=T.ORANGE if plus else T.GREEN, outline="")
            ic.create_text(11, 11, text="+" if plus else "✓", fill="#FFFFFF",
                           font=T.f(11, "bold"))
            box = tk.Frame(inner, bg="#FCFCFE")
            box.pack(side="left", fill="x", expand=True)
            name_lbl = tk.Label(box, text=name, bg="#FCFCFE", fg=T.TEXT,
                                font=T.f(12.5, "bold"), anchor="w")
            name_lbl.pack(fill="x")
            sub_lbl = tk.Label(box, text=sub, bg="#FCFCFE", fg=T.T4, font=T.f(11),
                               anchor="w")
            sub_lbl.pack(fill="x", pady=(2, 0))
            self._cells.append((name_lbl, sub_lbl))

        # 4) 日志
        sec4 = tk.Frame(body, bg=T.CARD)
        sec4.pack(fill="both", expand=True, padx=16, pady=(14, 14))
        tk.Label(sec4, text="运行日志", bg=T.CARD, fg=T.T4, font=T.f(11.5),
                 anchor="w").pack(fill="x", pady=(0, 7))
        self.log = T.LogBox(sec4, h=152)
        self.log.pack(fill="x")
        self.log.line("就绪。点右上角【开始更新 →】。", "")
        self.log.line("这一步不影响光合；只发抖音但缺商品ID，才会卡在挂车。", "dim")

        self.after_id = None
        self._poll()

    # ---------- 兼容旧调用 ----------
    def _log(self, text: str) -> None:
        self.q.put(("log", text))

    def _reset_run_btn(self) -> None:
        if not self.running:
            self.btn_run.set_text("开始更新 →")
            self.btn_run.set_command(self._start)

    def _toggle_dry(self, on: bool) -> None:
        self.dry_var.set(bool(on))
        self._reset_run_btn()

    # ---------- 动作 ----------
    def _pick_xlsx(self) -> None:
        cur = Path(self.taobao_var.get() or "")
        start = cur.parent if cur.parent.exists() else app_dir()
        p = filedialog.askopenfilename(title="选择淘宝源表（xlsx）", initialdir=str(start),
                                       filetypes=[("Excel 工作簿", "*.xlsx"),
                                                  ("所有文件", "*.*")])
        if p:
            self.taobao_var.set(p)
            self.state["taobao"] = p
            _save_state(self.state)
            self._reset_run_btn()
            self._load_counts()

    def _open_map(self) -> None:
        try:
            os.startfile(MAP_TABLE_URL)  # noqa: S606
        except Exception as exc:
            ui.error(self, "打不开", diag.body(exc, "打不开"))

    def _env_check(self) -> None:
        try:
            snap = env_check_snapshot()
        except Exception as exc:  # noqa: BLE001
            self._log(f"环境自检失败：{exc}")
            return
        self._log("=== 环境自检 ===")
        for name, ok, detail, must in snap["items"]:
            self._log(f"  {'✓' if ok else '✗'} {name}" + (f"（{detail}）" if not ok else ""))
        bad = [n for n, ok, _, must in snap["items"] if must and not ok]
        if bad:
            self._log(f"  ⚠ 缺：{'、'.join(bad)}——到第 1 步里补，补完再回来点开始更新")
        tb = Path(self.taobao_var.get() or "")
        self._log(f"淘宝源表：{'在' if tb.is_file() else '未找到，请点【选择文件…】'}")
        self._log("=== 自检结束 ===")

    def _load_counts(self) -> None:
        """后台数一下源表/对应表/抖店目录的行数，填进四联卡。"""
        source = self.taobao_var.get()
        def work():
            from .lifecycle import checkpoint
            n_src = n_map = n_cat = None
            try:
                from .updater import read_taobao_source
                n_src = len(read_taobao_source(Path(source)))
            except Exception:
                pass
            checkpoint()
            try:
                from .updater import read_current_map
                n_map = len(read_current_map())
            except Exception:
                pass
            checkpoint()
            try:
                from . import material_importer as mi
                n_cat = len(mi.catalog_pics(auto_fetch=False) or {})
            except Exception:
                pass
            self.app._ui(lambda: self._apply_counts(n_src, n_map, n_cat))
        self.app.workers.start(work, name="读取对照表统计")

    def _apply_counts(self, n_src, n_map, n_cat) -> None:
        if not T._alive(getattr(self, "card", None)):
            return
        for (name_lbl, _sub), n, word in zip(self._cells, (n_src, n_map, n_cat),
                                            ("淘宝源表", "现有对应表", "抖店商品")):
            if n is None or not T._alive(name_lbl):
                continue
            name_lbl.configure(text=f"{word} {n} {'行' if word != '抖店商品' else '个'}")

    def _skip(self) -> None:
        self.app.mark_skip(2)
        self.app.toast("已跳过对照表 —— 只发光合不影响")
        self.app.foot.set("第 2 步已跳过", 0)

    def _get_monitor_hub(self) -> MonitorHub:
        hub = getattr(self, "monitor_hub", None)
        if hub is not None:
            return hub
        app = getattr(self, "app", None)
        return getattr(app, "monitor_hub", None) or get_hub()

    def _start(self) -> None:
        if self.running:
            return
        xlsx = Path(self.taobao_var.get().strip())
        if not xlsx.is_file():
            ui.warn(self, "找不到淘宝源表", f"请先选一个 xlsx：\n{xlsx}")
            return
        hub = MapStep._get_monitor_hub(self)
        handle = hub.acquire_exclusive("map_update", "更新商品对照表")
        if handle is None:
            ui.warn(self, "已有任务正在监控运行", _MONITOR_BUSY_MSG)
            return

        started = False
        try:
            self.running = True
            self.btn_run.state(["disabled"])
            self.btn_run.set_text("更新中…")
            self.state["taobao"] = str(xlsx)
            self.state["dry_run"] = bool(self.dry_var.get())
            _save_state(self.state)
            dry = bool(self.dry_var.get())
            from . import runlog
            runlog.start_batch("更新商品对照表", {"淘宝源表": xlsx.name, "演练模式": dry})
            self.app.status("正在更新商品对照表…")
            thread = self.app.workers.start(
                self._worker, (xlsx, dry, handle), name="更新对照表",
            )
            if thread is not None:
                started = True
        except Exception as exc:  # noqa: BLE001
            self.q.put(("log", f"❌ 启动对照表更新失败：{type(exc).__name__}: {exc}", "no"))
            ui.error(self, "更新失败", diag.body(exc, "启动对照表更新失败"))
        finally:
            if not started:
                hub.finish(
                    handle.task_id,
                    MonitorSnapshot(
                        task_id=handle.task_id,
                        kind="map_update",
                        title="更新商品对照表",
                        phase="stopped",
                        round_no=1,
                        reason="对照表更新未启动",
                        active=False,
                        can_retry_now=False,
                        can_stop=False,
                    ),
                )
                self.running = False
                try:
                    self.btn_run.state(["!disabled"])
                    self.btn_run.set_text("开始更新 →")
                except Exception:
                    pass
                self.app.status_done("对照表更新未启动")

    def _worker(self, xlsx: Path, dry: bool, handle: MonitorHandle | None = None) -> None:
        hub = MapStep._get_monitor_hub(self)
        workers = getattr(getattr(self, "app", None), "workers", None)
        global_stop = getattr(workers, "stop", None)
        if handle is None:
            handle = hub.acquire_exclusive("map_update", "更新商品对照表")
            if handle is None:
                self.q.put(("log", f"⚠ {_MONITOR_BUSY_MSG}", "no"))
                self.q.put(("monitor_stopped", None))
                return
        elif hub.get_handle(handle.task_id) is None:
            hub.register(handle)
        last_round = 1
        final_phase = "done"
        final_reason = "对照表更新完成"
        sent_terminal = False
        sub_forward = make_subtask_status_forwarder(hub, handle, title_prefix="对照表更新")

        def _forward_status(snap: MonitorSnapshot) -> None:
            nonlocal last_round
            last_round = max(last_round, snap.round_no)
            sub_forward(snap)

        retry_kw: dict = {}
        delays = getattr(self, "_retry_backoff_delays", None)
        if delays:
            retry_kw["backoff_delays"] = tuple(delays)
        cool = getattr(self, "_create_cooldown_sec", None)
        if cool is not None:
            retry_kw["create_cooldown_sec"] = float(cool)

        try:
            from .updater import update_with_retry
            rep = update_with_retry(
                xlsx,
                progress=lambda pct, msg: self.q.put(("progress", (pct, msg))),
                log=lambda m: self.q.put(("log", m)),
                dry_run=dry,
                cancel_event=handle.cancel_event,
                global_stop=global_stop,
                retry_now_event=handle.retry_now_event,
                on_status=_forward_status,
                **retry_kw,
            )
            tb_only = sum(1 for a in rep["adds"] if a.get("tb") and not a.get("dy"))
            add_note = f"（其中仅淘宝待补抖音ID {tb_only} 行）" if tb_only else ""
            summary = (f"新增 {len(rep['adds'])} 行{add_note} · 更新 {len(rep['updates'])} 行 · "
                       f"需人工指定 {len(rep['pending_manual'])} 个 · "
                       f"用时 {rep['seconds']} 秒" + ("（演练模式，未写表）" if dry else ""))
            self.q.put(("log", ""))
            self.q.put(("log", "=== 结论 ===", "b"))
            self.q.put(("log", summary, "ok"))
            for pm in rep["pending_manual"][:50]:
                ids = "、".join(c["id"] for c in pm["cands"])
                self.q.put(("log", f"  需人工指定 {pm['kh']} → 候选 {ids}"))
            self.q.put(("log", f"明细日志：{log_dir() / 'product_map_update.log'}", "dim"))
            self.q.put(("adds", (len(rep["adds"]), dry)))
            final_phase = "done"
            final_reason = summary
            sent_terminal = True
            self.q.put(("done", rep))
        except MonitorStopped:
            final_phase = "stopped"
            final_reason = "已停止对照表更新监控"
            self.q.put(("log", "⚠ 已停止对照表更新监控重试", "no"))
            sent_terminal = True
            self.q.put(("monitor_stopped", None))
        except BaseException as exc:  # noqa: BLE001
            from .lifecycle import WorkStopped
            if isinstance(exc, WorkStopped):
                final_phase = "stopped"
                final_reason = "对照表更新已中断"
                if not (global_stop is not None and global_stop.is_set()):
                    msg = "后台任务已中断，部分操作结果待核对（请勿盲目重复提交）"
                    self.q.put(("log", f"⚠ {msg}", "no"))
                    sent_terminal = True
                    self.q.put(("error", RuntimeError(msg)))
                raise
            if not isinstance(exc, Exception):
                final_phase = "failed"
                final_reason = str(exc)
                raise
            final_phase = "failed"
            final_reason = str(exc)
            self.q.put(("log", f"❌ {type(exc).__name__}: {exc}", "no"))
            sent_terminal = True
            self.q.put(("error", exc))
        finally:
            hub.finish(
                handle.task_id,
                MonitorSnapshot(
                    task_id=handle.task_id,
                    kind="map_update",
                    title="更新商品对照表",
                    phase=final_phase,
                    round_no=last_round,
                    reason=final_reason,
                    active=False,
                    can_retry_now=False,
                    can_stop=False,
                ),
            )
            if not sent_terminal:
                self.running = False

    # ---------- 轮询 ----------
    def _poll(self) -> None:
        if not T._alive(getattr(self, "card", None)):
            return
        try:
            while True:
                item = self.q.get_nowait()
                kind, payload = item[0], item[1]
                tag = item[2] if len(item) > 2 else ""
                if kind == "log":
                    from . import runlog
                    self.log.insert("end", str(payload) + "\n", (tag,) if tag else ())
                    runlog.record("对照表更新", str(payload))
                elif kind == "progress":
                    pct, msg = payload  # type: ignore[misc]
                    self.app.status(f"{msg}", pct)
                elif kind == "adds":
                    n, dry = payload  # type: ignore[misc]
                    self._cells[3][0].configure(text=f"本次新增 {n} 行")
                    self._cells[3][1].configure(text="演练：未写入" if dry else "已写入对应表")
                elif kind == "done":
                    self.running = False
                    self.btn_run.state(["!disabled"])
                    self.btn_run.set_text("下一步 →")
                    self.btn_run.set_command(lambda: self.app.after_step(2, 3))
                    self.app.status_done("对照表更新完成")
                    if isinstance(payload, dict):
                        n_src = payload.get("src_count")
                        n_map = payload.get("after")
                        n_cat = None
                        try:
                            from . import material_importer as mi
                            n_cat = len(mi.catalog_pics(auto_fetch=False) or {})
                        except Exception:
                            n_cat = None
                        self._apply_counts(n_src, n_map, n_cat)
                elif kind == "monitor_stopped":
                    self.running = False
                    self.btn_run.state(["!disabled"])
                    self.btn_run.set_text("开始更新 →")
                    self.app.status_done("已停止对照表更新监控")
                elif kind == "error":
                    self.running = False
                    self.btn_run.state(["!disabled"])
                    self.btn_run.set_text("开始更新 →")
                    self.app.status_done("更新失败")
                    ui.error(self, "更新失败", diag.body(payload, "更新失败"))
        except queue.Empty:
            pass
        if T._alive(getattr(self, "card", None)):
            try:
                self.app.after(120, self._poll)
            except Exception:
                pass


def env_check_snapshot() -> dict:
    from . import env_check
    return env_check.snapshot()
