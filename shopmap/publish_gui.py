"""「③ 发布执行」面板（ttk.Frame）。

发布动作不再经过钉钉表格里的「点击发布」按钮和后台轮询：
这一页自己读主表、自己点名执行 mpau，点【发布选中的】即授权。

安全默认值：
- 「演练模式（不真发）」默认**不勾** → 不勾就是真发；
  勾上则只填表不提交。
- 小红书那一路脚本**只填表并弹窗**，最后「发布」必须真人点
  （平台 2026-03 治理公告把"工具自动发布笔记"列为治理对象）。
- 商品ID 只认「商品对应表」，查不到就拒绝发布并标【请更新商品对照表】。
- 「写回表格状态」可关：关掉就只看界面结果，不动钉钉主表。
"""
from __future__ import annotations

import contextlib
import io
import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from .publish import executor as ex
from .publish.platforms import PLATFORM_ORDER
from . import ui_mode as ui
from .settings import (chromium_path, douyin_shop_cookie, ffmpeg_exe,
                       mpau_cookie, mpau_exe)

PLAT_LABEL = {"tmall": "光合", "douyin": "抖音", "xiaohongshu": "小红书"}
# 三个平台勾选列在 Treeview 里的位置（#1 起算）
PLAT_COL = {"tmall": "#5", "douyin": "#6", "xiaohongshu": "#7"}


def _age_days(path) -> "int | None":
    """cookie 文件多久之前更新的（天）。用来提示"该重新扫码了"。"""
    try:
        import time
        return int((time.time() - path.stat().st_mtime) / 86400)
    except Exception:
        return None


class _Tee(io.TextIOBase):
    """把 executor 里的 print 收进 GUI 的日志队列。"""

    def __init__(self, q: "queue.Queue"):
        self.q = q

    def write(self, s: str) -> int:  # noqa: D102
        for line in s.splitlines():
            if line.strip():
                self.q.put(("log", line))
        return len(s)

    def flush(self) -> None:  # noqa: D102
        pass


class PublishPanel(ttk.Frame):
    def __init__(self, master) -> None:
        super().__init__(master)
        self.rows: list[dict] = []          # 主表原始行（与树同序）
        self.by_rid: dict[str, dict] = {}   # recordId -> 行
        self.plans: dict[str, dict] = {}    # recordId -> {platform: plan}
        self.checked: dict[str, bool] = {}  # recordId -> 是否要发
        self.plat_on: dict[str, dict] = {}  # recordId -> {platform: bool}
        self.q: "queue.Queue[tuple[str, object]]" = queue.Queue()
        self.running = False

        self.dry_var = tk.BooleanVar(value=False)
        self.writeback_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="就绪")
        self.env_var = tk.StringVar(value="未检查")
        self.plat_vars = {k: tk.BooleanVar(value=True) for k in PLATFORM_ORDER}

        self._build()
        self.after(120, self._poll)

    # ---------- 界面 ----------
    def _build(self) -> None:
        top = ttk.LabelFrame(self, text="发布环境")
        top.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 4))
        ttk.Button(top, text="环境自检", command=self._env_check).grid(row=0, column=0, padx=(8, 6), pady=5)
        ttk.Button(top, text="读取主表待发布行", command=self._load_rows).grid(row=0, column=1, padx=(0, 6), pady=5)
        ttk.Label(top, textvariable=self.env_var).grid(row=0, column=2, sticky="w", padx=(0, 8), pady=5)
        ttk.Button(top, text="登录光合（扫码）", command=self._login_tmall).grid(row=1, column=0, padx=(8, 6), pady=(0, 5))
        ttk.Button(top, text="检查光合登录态", command=self._check_tmall).grid(row=1, column=1, padx=(0, 6), pady=(0, 5))
        ttk.Label(top, text="光合 cookie 会过期（实测会话令牌只活几天），过期后发布必失败 —— 先扫码重新登录").grid(
            row=1, column=2, sticky="w", padx=(0, 8), pady=(0, 5))

        bar = ttk.Frame(self)
        bar.grid(row=1, column=0, sticky="ew", padx=8, pady=4)
        ttk.Button(bar, text="全选行", command=lambda: self._set_all_rows(True)).grid(row=0, column=0, padx=(0, 6))
        ttk.Button(bar, text="全不选", command=lambda: self._set_all_rows(False)).grid(row=0, column=1, padx=(0, 10))
        ttk.Label(bar, text="平台：").grid(row=0, column=2, padx=(0, 4))
        for i, key in enumerate(PLATFORM_ORDER):
            ttk.Checkbutton(bar, text=PLAT_LABEL[key], variable=self.plat_vars[key],
                            command=self._apply_platform_bulk).grid(row=0, column=3 + i, padx=(0, 8))
        ttk.Checkbutton(bar, text="演练模式（不真发）", variable=self.dry_var).grid(row=0, column=6, padx=(0, 10))
        ttk.Checkbutton(bar, text="写回表格状态", variable=self.writeback_var).grid(row=0, column=7, padx=(0, 8))
        self.btn_run = ttk.Button(bar, text="发布选中的", command=self._start)
        self.btn_run.grid(row=0, column=8, padx=(0, 8))

        ttk.Label(self, text=(
            "⚠ 不勾「演练模式」= 真发布。演练模式下小红书那一路会整个跳过："
            "mpau 的小红书没有 --dry-run 开关，它是「脚本填表 + 弹窗 + 真人点发布」，"
            "弹窗出来若你亲手点了「发布」就是真发布了。"),
            foreground="#a11", wraplength=1120, justify="left").grid(row=2, column=0, sticky="w", padx=12, pady=(0, 4))

        ttk.Label(self, text="待发布清单（点「发」列选中该行；点光合/抖音/小红书三列切换该行发到哪些平台）").grid(
            row=3, column=0, sticky="w", padx=12)
        cols = ("sel", "sort", "kh", "title", "tmall", "douyin", "xhs",
                "tb", "dy", "video", "state")
        self.tree = ttk.Treeview(self, columns=cols, show="headings", height=9)
        for cid, title, w in (("sel", "发", 32), ("sort", "排序", 44), ("kh", "款号", 96),
                              ("title", "标题", 190), ("tmall", "光合", 44), ("douyin", "抖音", 44),
                              ("xhs", "小红书", 52), ("tb", "光合商品ID", 110),
                              ("dy", "抖音商品ID", 165), ("video", "视频", 150), ("state", "校验", 220)):
            self.tree.heading(cid, text=title)
            self.tree.column(cid, width=w, anchor="w")
        self.tree.grid(row=4, column=0, sticky="nsew", padx=8, pady=4)
        self.tree.bind("<Button-1>", self._on_click)
        self.grid_rowconfigure(4, weight=1)
        self.grid_columnconfigure(0, weight=1)

        ttk.Label(self, text="执行结果").grid(row=5, column=0, sticky="w", padx=12, pady=(6, 0))
        rcols = ("row", "plat", "ok", "note")
        self.rtree = ttk.Treeview(self, columns=rcols, show="headings", height=6)
        for cid, title, w in (("row", "款号", 110), ("plat", "平台", 60),
                              ("ok", "结果", 70), ("note", "说明 / 日志·截图路径", 640)):
            self.rtree.heading(cid, text=title)
            self.rtree.column(cid, width=w, anchor="w")
        self.rtree.grid(row=6, column=0, sticky="nsew", padx=8, pady=4)
        self.grid_rowconfigure(6, weight=1)

        self.progress = ttk.Progressbar(self, mode="indeterminate")
        self.progress.grid(row=7, column=0, sticky="ew", padx=8, pady=4)
        ttk.Label(self, textvariable=self.status_var).grid(row=8, column=0, sticky="w", padx=10)

        self.log = ScrolledText(self, height=8, font=("Consolas", 9), wrap="word")
        self.log.grid(row=9, column=0, sticky="nsew", padx=8, pady=6)
        self.grid_rowconfigure(9, weight=0)

    # ---------- 数据 ----------
    def _env_check(self) -> None:
        bits = []
        exe = mpau_exe()
        bits.append(("mpau", exe.is_file(), str(exe)))
        ff = ffmpeg_exe()
        bits.append(("ffmpeg", ff.is_file(), str(ff)))
        for plat in PLATFORM_ORDER:
            c = mpau_cookie(plat, "main")
            age = _age_days(c)
            bits.append((f"{PLAT_LABEL[plat]}cookie", c.is_file(),
                         f"{c.name}" + (f"（{age}天前）" if age is not None else "")))
        sc = douyin_shop_cookie()
        bits.append(("抖店登录态", sc.is_file(), sc.name))
        ch = chromium_path()
        bits.append(("浏览器", bool(ch), ch or "缺失"))
        missing = [b[0] for b in bits if not b[1]]
        self.env_var.set(" / ".join(f"{n}{'✓' if ok else '✗'}" for n, ok, _ in bits))
        self.q.put(("log", "=== 发布环境自检 ==="))
        for n, ok, p in bits:
            self.q.put(("log", f"  {'✓' if ok else '✗'} {n}: {p}"))
        if missing:
            self.q.put(("log", f"⚠ 缺：{'、'.join(missing)}（发布一定失败，先补齐）"))
        self.q.put(("log", "提示：光合 cookie 过期时 mpau 只说「cookie is missing or expired」，"
                           "点【检查光合登录态】可确认，失效了点【登录光合（扫码）】重登。"))
        self.q.put(("log", "=== 自检结束 ==="))

    def _login_tmall(self) -> None:
        """扫码重登光合（要人操作，弹浏览器）。"""
        self.q.put(("log", "正在打开光合登录窗口，请在浏览器里扫码登录…"))
        threading.Thread(target=self._login_tmall_worker, daemon=True).start()

    def _login_tmall_worker(self) -> None:
        from .publish import login as mlogin
        r = mlogin.login("tmall", "main")
        self.q.put(("log", ("✓ 光合登录完成" if r["ok"] else "✗ 光合登录失败") + f"\n{r['out'][-800:]}"))

    def _check_tmall(self) -> None:
        self.q.put(("log", "正在校验光合登录态（要开一次浏览器，约 10 秒）…"))
        threading.Thread(target=self._check_tmall_worker, daemon=True).start()

    def _check_tmall_worker(self) -> None:
        from .publish import login as mlogin
        r = mlogin.check("tmall", "main")
        self.q.put(("log", ("✓ 光合登录态有效" if r["ok"] else "✗ 光合登录态失效，请点【登录光合（扫码）】")
                           + f"\n{r['out'][-600:]}"))

    def _load_rows(self) -> None:
        if self.running:
            return
        self.q.put(("log", "正在读分发主表…"))
        try:
            rows = ex.dws.read_rows()
        except Exception as exc:  # noqa: BLE001
            ui.error(self, "读表失败", str(exc))
            return
        usable = [r for r in rows if ex.dws.row_value(r, "视频路径").strip()]
        self.rows = usable
        self.by_rid = {r.get("recordId", ""): r for r in usable}
        self.tree.delete(*self.tree.get_children())
        self.checked = {}
        self.plat_on = {}
        for r in usable:
            rid = r.get("recordId", "")
            plans = {}
            for key in PLATFORM_ORDER:
                try:
                    plans[key] = ex.plan_for(r, key, ignore_status=True)
                except Exception as exc:  # noqa: BLE001
                    plans[key] = {"action": "skip", "reason": f"校验异常：{exc}"}
            self.plans[rid] = plans
            tb = plans.get("tmall", {})
            dy = plans.get("douyin", {})
            self.tree.insert("", "end", values=(
                "", ex.dws.row_value(r, "排序"), ex.kuanhao_of(r) or "-",
                ex.dws.row_value(r, "标题")[:38] or "-", "", "", "",
                tb.get("商品ID") or "-", dy.get("商品ID") or "-",
                ex.dws.row_value(r, "视频路径").split("\\")[-1], ""))
            self.checked[rid] = False
            self.plat_on[rid] = {k: (plans[k].get("action") == "run") for k in PLATFORM_ORDER}
        for iid in self.tree.get_children():
            self._refresh_row(iid)
        self.q.put(("log", f"主表共 {len(rows)} 行，其中 {len(usable)} 行有视频路径，已列出"))
        self.q.put(("log", "勾选要发的行（点「发」列），再点【发布选中的】"))

    def _on_click(self, event):
        if self.tree.identify_region(event.x, event.y) != "cell":
            return
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        col = self.tree.identify_column(event.x)
        rid = self.rows[self.tree.index(iid)].get("recordId", "")
        if col == "#1":
            self.checked[rid] = not self.checked.get(rid, False)
        else:
            for key, c in PLAT_COL.items():
                if col == c:
                    self.plat_on[rid][key] = not self.plat_on[rid].get(key, False)
                    break
            else:
                return
        self._refresh_row(iid)

    def _set_all_rows(self, v: bool):
        for iid in self.tree.get_children():
            rid = self.rows[self.tree.index(iid)].get("recordId", "")
            self.checked[rid] = v
            self._refresh_row(iid)

    def _apply_platform_bulk(self):
        """顶部三个平台复选框：把所有行一起设为同一状态。"""
        for iid in self.tree.get_children():
            rid = self.rows[self.tree.index(iid)].get("recordId", "")
            for k in PLATFORM_ORDER:
                self.plat_on[rid][k] = bool(self.plat_vars[k].get())
            self._refresh_row(iid)

    def _refresh_row(self, iid):
        rid = self.rows[self.tree.index(iid)].get("recordId", "")
        vals = list(self.tree.item(iid, "values"))
        vals[0] = "✓" if self.checked.get(rid) else ""
        marks = []
        for idx, key in enumerate(PLATFORM_ORDER):
            on = self.plat_on[rid].get(key, False)
            p = self.plans[rid].get(key, {})
            vals[4 + idx] = ("✓" if on else "") + ("" if p.get("action") == "run" else "✗")
            if on:
                marks.append(f"{PLAT_LABEL[key]}:{'✓' if p.get('action') == 'run' else '✗'}")
        vals[10] = " ".join(marks) or "-"
        self.tree.item(iid, values=vals)

    # ---------- 执行 ----------
    def _start(self):
        if self.running:
            return
        picked = []
        for iid in self.tree.get_children():
            rid = self.rows[self.tree.index(iid)].get("recordId", "")
            if not self.checked.get(rid):
                continue
            plats = [k for k in PLATFORM_ORDER if self.plat_on[rid].get(k)]
            if plats:
                picked.append((rid, plats))
        if not picked:
            ui.warn(self, "没选", "请先勾选要发布的行，并确认平台")
            return

        dry = bool(self.dry_var.get())
        commit = bool(self.writeback_var.get())
        if dry:
            # 演练时跳过小红书：mpau 的 xiaohongshu 没有 --dry-run 开关，
            # 那一路是「脚本填表 + 弹窗 + 真人点」，演练弹窗出来只会让人误点成真发。
            dropped = [r for r, p in picked if "xiaohongshu" in p]
            if dropped:
                picked = [(rid, [p for p in plats if p != "xiaohongshu"])
                          for rid, plats in picked]
                picked = [(rid, p) for rid, p in picked if p]
                self.q.put(("log", f"演练模式跳过了 {len(dropped)} 行的小红书"
                                   f"（该平台没有演练开关：脚本只填表，发布必须真人点）"))
        # 汇总：目标平台 / 标题 / 商品ID 各一条，发布前摆在这里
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
                                   f" 商品ID={p.get('商品ID') or '（不挂商品）'}"
                                   f" 声明={p.get('声明')}")
        self.q.put(("log", "=== 发布汇总 ==="))
        for line in summary:
            self.q.put(("log", line))
        self.q.put(("log", "=== 开始执行 ==="))

        self.rtree.delete(*self.rtree.get_children())
        self.running = True
        self.btn_run.state(["disabled"])
        self.progress.start(12)
        self.status_var.set("执行中…")
        threading.Thread(target=self._worker, args=(picked, dry, commit), daemon=True).start()

    def _worker(self, picked, dry: bool, commit: bool):
        tee = _Tee(self.q)
        try:
            # 小红书要等真人点发布（最长 70 分钟），单独一个线程，别把光合/抖音堵住。
            xhs = [(rid, plats) for rid, plats in picked if "xiaohongshu" in plats]
            rest = [(rid, [p for p in plats if p != "xiaohongshu"]) for rid, plats in picked]
            rest = [(rid, plats) for rid, plats in rest if plats]

            t = None
            if xhs:
                t = threading.Thread(target=self._run_rows,
                                     args=(xhs, dry, commit, tee), daemon=True)
                t.start()
            if rest:
                self._run_rows(rest, dry, commit, tee)
            if t:
                self.q.put(("log", "小红书那一路在等真人点发布，其余平台已跑完"))
                t.join()
        except Exception as exc:  # noqa: BLE001
            self.q.put(("log", f"❌ {type(exc).__name__}: {exc}"))
            self.q.put(("error", exc))
        finally:
            self.q.put(("done", None))

    def _run_rows(self, picked, dry: bool, commit: bool, tee):
        mode = "dry-run" if dry else "publish"
        for rid, plats in picked:
            row = self.by_rid.get(rid)
            if row is None:
                continue
            kh = ex.kuanhao_of(row) or "-"
            try:
                with contextlib.redirect_stdout(tee):
                    outs = ex.execute_row(row, mode=mode, commit=commit,
                                          confirm_public=not dry, platforms=plats,
                                          ignore_status=True)
            except Exception as exc:  # noqa: BLE001
                self.q.put(("result", (kh, "全部", "失败", f"{type(exc).__name__}: {exc}", "")))
                continue
            for key, res in outs.items():
                if res.get("skipped_platform"):
                    self.q.put(("result", (kh, PLAT_LABEL[key], "跳过",
                                           "该平台没有演练模式，跑一次就是真发", "")))
                    continue
                if res.get("action") == "skip":
                    self.q.put(("result", (kh, PLAT_LABEL[key], "跳过", res.get("reason", ""), "")))
                    continue
                ok = bool(res.get("ok"))
                note = res.get("error") or ("演练完成（未提交）" if res.get("dry_run")
                                            else f"作品id={res.get('work_id') or '-'}")
                self.q.put(("result", (kh, PLAT_LABEL[key], "成功" if ok else "失败",
                                       note, res.get("log") or "")))

    # ---------- 事件循环 ----------
    def _poll(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.log.insert("end", str(payload) + "\n")
                    self.log.see("end")
                elif kind == "status":
                    self.status_var.set(str(payload))
                elif kind == "result":
                    kh, plat, ok, note, shot = payload
                    self.rtree.insert("", "end", values=(
                        kh, plat, ok, (note + ("  |  " + shot if shot else ""))[:500]))
                elif kind == "done":
                    self.running = False
                    self.btn_run.state(["!disabled"])
                    self.progress.stop()
                    self.status_var.set("完成")
                elif kind == "error":
                    self.running = False
                    self.btn_run.state(["!disabled"])
                    self.progress.stop()
                    ui.error(self, "发布失败", str(payload))
        except queue.Empty:
            pass
        self.after(120, self._poll)
