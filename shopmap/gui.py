"""「商品对照表自动更新」图形界面（tkinter）。

给不熟命令行的人用：打开 → 选淘宝源表 → 点【开始更新】→ 看进度条和日志。

设计要点：
- 重活放后台线程（抓抖店要开浏览器、翻 20 页），界面不卡死；进度靠 queue 回传。
- 界面**不会**自己动表：只有点了【开始更新】并且没勾「演练模式」才会写。
- 环境自检在启动时就把话说清楚：钉钉登录没？浏览器运行时在不在？抖店登录态在不在？淘宝源表找没找到？
"""
from __future__ import annotations

import json
import os
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from . import ui_mode as ui
from .settings import (DEFAULT_TAOBAO_XLSX, app_dir, chromium_path, install_chromium,
                       log_dir, work_dir)

STATE_FILE = work_dir() / "updater_state.json"
MAP_TABLE_URL = ("https://alidocs.dingtalk.com/i/nodes/2Amq4vjg89ya0wz4TYp29R5483kdP0wQ"
                 "?iframeQuery=entrance%3Ddata%26sheetId%3DogdbxPX")


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(st: dict) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


class UpdaterPanel(ttk.Frame):
    """「对照表自动更新」面板。

    以前是独立窗口，现在挂在一键分发工具的第一个页签里。
    """

    def __init__(self, master) -> None:
        super().__init__(master)

        self.q: "queue.Queue[tuple[str, object]]" = queue.Queue()
        self.state = _load_state()
        self.running = False

        default_xlsx = self.state.get("taobao") or DEFAULT_TAOBAO_XLSX
        self.taobao_var = tk.StringVar(value=default_xlsx)
        self.dry_var = tk.BooleanVar(value=bool(self.state.get("dry_run", True)))
        self.status_var = tk.StringVar(value="就绪")
        self.summary_var = tk.StringVar(value="")

        self._build()
        self.after(120, self._poll)
        self.after(300, self._env_check)

    def _build(self) -> None:
        pad = {"padx": 10, "pady": 5}
        top = ttk.LabelFrame(self, text="数据源")
        top.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 4))
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="淘宝源表：").grid(row=0, column=0, sticky="w", **pad)
        ttk.Entry(top, textvariable=self.taobao_var).grid(row=0, column=1, sticky="ew", **pad)
        ttk.Button(top, text="选择文件…", command=self._pick_xlsx).grid(row=0, column=2, **pad)
        ttk.Label(top, text="说明：淘宝源表要含「商家编码」列（= 货号）。程序用它和抖店目录对号入座。").grid(
            row=1, column=0, columnspan=3, sticky="w", padx=10, pady=(0, 8))

        bar = ttk.Frame(self)
        bar.grid(row=1, column=0, sticky="ew", padx=10, pady=4)
        bar.columnconfigure(4, weight=1)
        self.btn_run = ttk.Button(bar, text="开始更新", command=self._start)
        self.btn_run.grid(row=0, column=0, padx=(0, 8))
        ttk.Button(bar, text="登录抖店（扫码）", command=self._login_shop).grid(row=0, column=1, padx=(0, 8))
        ttk.Button(bar, text="准备浏览器", command=self._prepare_browser).grid(row=0, column=2, padx=(0, 8))
        ttk.Button(bar, text="打开对照表", command=self._open_map).grid(row=0, column=3, padx=(0, 8))
        ttk.Checkbutton(bar, text="演练模式（只算不写表）", variable=self.dry_var).grid(row=0, column=4, sticky="w")

        self.progress = ttk.Progressbar(self, mode="determinate", maximum=100)
        self.progress.grid(row=2, column=0, sticky="ew", padx=10, pady=4)
        ttk.Label(self, textvariable=self.status_var).grid(row=3, column=0, sticky="w", padx=12)

        self.log = ScrolledText(self, height=22, font=("Consolas", 9), wrap="word")
        self.log.grid(row=4, column=0, sticky="nsew", padx=10, pady=6)
        self.grid_rowconfigure(4, weight=1)
        self.grid_columnconfigure(0, weight=1)
        ttk.Label(self, textvariable=self.summary_var, foreground="#0a5c2a",
                  font=("Microsoft YaHei UI", 10)).grid(row=5, column=0, sticky="w", padx=12, pady=(0, 8))

    def _log(self, text: str) -> None:
        self.q.put(("log", text))

    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.log.insert("end", str(payload) + "\n")
                    self.log.see("end")
                elif kind == "summary":
                    self.summary_var.set(str(payload))
                elif kind == "progress":
                    pct, msg = payload  # type: ignore[misc]
                    self.progress["value"] = pct
                    self.status_var.set(f"{pct}%  {msg}")
                elif kind == "done":
                    self.running = False
                    self.btn_run.state(["!disabled"])
                    self.progress["value"] = 100
                elif kind == "error":
                    self.running = False
                    self.btn_run.state(["!disabled"])
                    ui.error(self, "更新失败", str(payload))
        except queue.Empty:
            pass
        self.after(120, self._poll)

    def _pick_xlsx(self) -> None:
        cur = Path(self.taobao_var.get() or "")
        start = cur.parent if cur.parent.exists() else app_dir()
        p = filedialog.askopenfilename(title="选择淘宝源表（xlsx）", initialdir=str(start),
                                       filetypes=[("Excel 工作簿", "*.xlsx"), ("所有文件", "*.*")])
        if p:
            self.taobao_var.set(p)
            self.state["taobao"] = p
            _save_state(self.state)

    def _open_map(self) -> None:
        try:
            os.startfile(MAP_TABLE_URL)  # noqa: S606
        except Exception as exc:
            ui.error(self, "打不开", str(exc))

    def _login_shop(self) -> None:
        self._log("正在打开抖店登录窗口，请在窗口里扫码登录（最多 30 分钟）…")
        threading.Thread(target=self._login_worker, daemon=True).start()

    def _login_worker(self) -> None:
        try:
            from .shop_login import login
            login(keep_minutes=30, log=lambda m: self.q.put(("log", m)))
            self.q.put(("log", "登录流程结束（窗口已关闭）"))
        except Exception as exc:  # noqa: BLE001
            self.q.put(("error", exc))

    def _prepare_browser(self) -> None:
        if chromium_path():
            self._log(f"浏览器运行时已就绪：{chromium_path()}")
            return
        threading.Thread(target=self._browser_worker, daemon=True).start()

    def _browser_worker(self) -> None:
        ok = install_chromium(log=lambda m: self.q.put(("log", m)))
        if ok and chromium_path():
            self.q.put(("log", f"浏览器就绪：{chromium_path()}"))
        else:
            self.q.put(("error", "浏览器运行时准备失败"))

    def _env_check(self) -> None:
        self._log("=== 环境自检 ===")
        try:
            from . import dws_client as dws
            st = dws.auth_status()
            ok = st.get("authenticated")
            self._log(f"钉钉登录：{'正常' if ok else '未登录'}（{st.get('corp_name') or '-'} / {st.get('user_name') or '-'}）")
            if not ok:
                self._log("  ⚠ 未登录：读表格会失败。请在命令行执行 dws auth login 后重开本程序。")
        except Exception as exc:
            self._log(f"钉钉登录检查失败：{exc}")
        ch = chromium_path()
        self._log(f"浏览器运行时：{ch or '缺失（请点【准备浏览器】下载，约 150MB）'}")
        shop_state = work_dir() / "shop_cookies" / "douyin_shop.json"
        self._log(f"抖店登录态：{'在' if shop_state.is_file() else '缺失（请点【登录抖店（扫码）】）'}")
        tb = Path(self.taobao_var.get() or "")
        self._log(f"淘宝源表：{'在' if tb.is_file() else '未找到，请点【选择文件…】'}")
        self._log("=== 自检结束 ===")

    def _start(self) -> None:
        if self.running:
            return
        xlsx = Path(self.taobao_var.get().strip())
        if not xlsx.is_file():
            ui.warn(self, "找不到淘宝源表", f"请先选一个 xlsx：\n{xlsx}")
            return
        self.running = True
        self.btn_run.state(["disabled"])
        self.progress["value"] = 0
        self.summary_var.set("")
        self.state["taobao"] = str(xlsx)
        self.state["dry_run"] = bool(self.dry_var.get())
        _save_state(self.state)
        dry = bool(self.dry_var.get())
        threading.Thread(target=self._worker, args=(xlsx, dry), daemon=True).start()

    def _worker(self, xlsx: Path, dry: bool) -> None:
        try:
            from .updater import update
            rep = update(xlsx,
                         progress=lambda pct, msg: self.q.put(("progress", (pct, msg))),
                         log=lambda m: self.q.put(("log", m)),
                         dry_run=dry)
            summary = (f"新增 {len(rep['adds'])} 行 · 更新 {len(rep['updates'])} 行 · "
                       f"需人工指定 {len(rep['pending_manual'])} 个 · "
                       f"人工指定行有变动 {len(rep['manual_changed'])} 个 · "
                       f"用时 {rep['seconds']} 秒" + ("（演练模式，未写表）" if dry else ""))
            self.q.put(("log", ""))
            self.q.put(("log", "=== 结论 ==="))
            self.q.put(("log", summary))
            for pm in rep["pending_manual"][:50]:
                ids = "、".join(c["id"] for c in pm["cands"])
                self.q.put(("log", f"  需人工指定 {pm['kh']} → 候选 {ids}"))
            self.q.put(("log", f"明细日志：{log_dir() / 'product_map_update.log'}"))
            self.q.put(("summary", summary))
            self.q.put(("progress", (100, "完成")))
            self.q.put(("done", None))
        except Exception as exc:  # noqa: BLE001
            self.q.put(("log", f"❌ {type(exc).__name__}: {exc}"))
            self.q.put(("error", exc))
