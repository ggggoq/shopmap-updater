"""「素材批量导入」面板（ttk.Frame）。

挂在一键分发工具的第二个页签里：选文件夹 → 扫描 → 勾选 → 导入（主图 + AI 文案）。
"""
from __future__ import annotations

import json
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from . import material_importer as mi
from . import ui_mode as ui
from .settings import chromium_path, install_chromium, work_dir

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


class ImporterPanel(ttk.Frame):
    def __init__(self, master) -> None:
        super().__init__(master)
        self.items: list[mi.VideoItem] = []
        self.checked: dict[str, bool] = {}
        self.q: "queue.Queue[tuple[str, object]]" = queue.Queue()
        self.running = False

        st = _load_state()
        self.folder_var = tk.StringVar(value=st.get("folder") or DEFAULT_FOLDER)
        self.img_var = tk.BooleanVar(value=True)
        self.ai_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="就绪")

        self._build()
        self.after(120, self._poll)

    # ---------- 界面 ----------
    def _build(self) -> None:
        top = ttk.LabelFrame(self, text="素材来源")
        top.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 4))
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="素材文件夹：").grid(row=0, column=0, sticky="w", padx=8, pady=5)
        ttk.Entry(top, textvariable=self.folder_var).grid(row=0, column=1, sticky="ew", padx=4, pady=5)
        ttk.Button(top, text="选择…", command=self._pick).grid(row=0, column=2, padx=(0, 8))
        ttk.Label(top, text="文件名以款号开头（KF95497432 (2).mp4）→ 自动查「商品对应表」拿商品ID").grid(
            row=1, column=0, columnspan=3, sticky="w", padx=8, pady=(0, 8))

        env = ttk.LabelFrame(self, text="环境准备（第一次用先在这里过一遍）")
        env.grid(row=1, column=0, sticky="ew", padx=8, pady=4)
        ttk.Button(env, text="环境自检", command=self._env_check).grid(row=0, column=0, padx=(8, 6), pady=5)
        ttk.Button(env, text="登录抖店（扫码）", command=self._login_shop).grid(row=0, column=1, padx=(0, 6), pady=5)
        ttk.Button(env, text="准备浏览器", command=self._prepare_browser).grid(row=0, column=2, padx=(0, 8), pady=5)
        self.env_var = tk.StringVar(value="未检查")
        ttk.Label(env, textvariable=self.env_var).grid(row=0, column=3, sticky="w", padx=(0, 8), pady=5)

        bar = ttk.Frame(self)
        bar.grid(row=2, column=0, sticky="ew", padx=8, pady=4)
        ttk.Button(bar, text="扫描文件夹", command=self._scan).grid(row=0, column=0, padx=(0, 8))
        ttk.Button(bar, text="全选", command=lambda: self._set_all(True)).grid(row=0, column=1, padx=(0, 6))
        ttk.Button(bar, text="全不选", command=lambda: self._set_all(False)).grid(row=0, column=2, padx=(0, 8))
        ttk.Button(bar, text="刷新抖店目录", command=self._refresh_catalog).grid(row=0, column=3, padx=(0, 10))
        ttk.Checkbutton(bar, text="上传主图（AI 需要图片才能写文案）",
                        variable=self.img_var).grid(row=0, column=4, padx=(0, 8))
        ttk.Checkbutton(bar, text="跑 AI 生成标题/正文/话题",
                        variable=self.ai_var).grid(row=0, column=5, padx=(0, 8))
        self.btn_run = ttk.Button(bar, text="开始导入", command=self._start)
        self.btn_run.grid(row=0, column=6, padx=(0, 8))

        cols = ("sel", "name", "kh", "tb", "dy", "note")
        self.tree = ttk.Treeview(self, columns=cols, show="headings", height=12)
        for cid, title, w in (("sel", "", 34), ("name", "视频文件", 230), ("kh", "款号", 110),
                              ("tb", "光合商品ID", 120), ("dy", "抖音商品ID", 190), ("note", "状态", 300)):
            self.tree.heading(cid, text=title)
            self.tree.column(cid, width=w, anchor="w")
        self.tree.grid(row=3, column=0, sticky="nsew", padx=8, pady=4)
        self.tree.bind("<Button-1>", self._on_click)
        self.grid_rowconfigure(3, weight=1)
        self.grid_columnconfigure(0, weight=1)

        self.progress = ttk.Progressbar(self, mode="determinate", maximum=100)
        self.progress.grid(row=4, column=0, sticky="ew", padx=8, pady=4)
        ttk.Label(self, textvariable=self.status_var).grid(row=5, column=0, sticky="w", padx=10)

        self.log = ScrolledText(self, height=7, font=("Consolas", 9), wrap="word")
        self.log.grid(row=6, column=0, sticky="nsew", padx=8, pady=6)
        self.grid_rowconfigure(6, weight=0)

    # ---------- 环境准备 ----------
    def _env_check(self) -> None:
        """检查能不能完整跑通导入：钉钉登录 / 浏览器 / 抖店登录态 / dws shim。"""
        self.q.put(("log", "=== 环境自检 ==="))
        try:
            from . import dws_client as dws
            st = dws.auth_status()
            ok = st.get("authenticated")
            self.q.put(("log", f"钉钉登录：{'正常' if ok else '未登录'}（{st.get('corp_name') or '-'} / {st.get('user_name') or '-'}）"))
            if not ok:
                self.q.put(("log", "  ⚠ 未登录：读表格会失败。请在命令行执行 dws auth login 后重开本程序。"))
        except Exception as exc:
            self.q.put(("log", f"钉钉登录检查失败：{exc}"))
        ch = chromium_path()
        self.q.put(("log", f"浏览器运行时：{ch or '缺失（请点【准备浏览器】下载，约 150MB）'}"))
        shop_state = work_dir() / "shop_cookies" / "douyin_shop.json"
        self.q.put(("log", f"抖店登录态：{'在' if shop_state.is_file() else '缺失（请点【登录抖店（扫码）】）'}"))
        shim_ok, shim_msg = mi.shim_status()
        self.q.put(("log", f"dws shim（附件上传/AI 生成）：{shim_msg}"))
        self.q.put(("log", "=== 自检结束 ==="))
        self.env_var.set(
            f"钉钉 {'✓' if ok else '✗'} · 浏览器 {'✓' if ch else '✗'} · "
            f"抖店登录态 {'✓' if shop_state.is_file() else '✗'} · dws shim {'✓' if shim_ok else '✗'}")

    def _login_shop(self) -> None:
        self.q.put(("log", "正在打开抖店登录窗口，请在窗口里扫码登录（最多 30 分钟）…"))
        threading.Thread(target=self._login_worker, daemon=True).start()

    def _login_worker(self) -> None:
        try:
            from .shop_login import login
            login(keep_minutes=30, log=lambda m: self.q.put(("log", m)))
            self.q.put(("log", "登录流程结束（窗口已关闭）"))
            self.q.put(("log", "提示：目录快照是导入时自动抓的，也可以点【刷新抖店目录】立刻抓一次。"))
        except Exception as exc:  # noqa: BLE001
            self.q.put(("error", exc))

    def _prepare_browser(self) -> None:
        if chromium_path():
            self.q.put(("log", f"浏览器运行时已就绪：{chromium_path()}"))
            return
        threading.Thread(target=self._browser_worker, daemon=True).start()

    def _browser_worker(self) -> None:
        ok = install_chromium(log=lambda m: self.q.put(("log", m)))
        self.q.put(("log", f"浏览器就绪：{chromium_path()}" if ok else "浏览器运行时准备失败"))

    # ---------- 动作 ----------
    def _pick(self) -> None:
        p = filedialog.askdirectory(title="选择素材文件夹", initialdir=self.folder_var.get())
        if p:
            self.folder_var.set(p)
            self.state = {"folder": p}
            _save_state(self.state)

    def _on_click(self, event):
        if self.tree.identify_region(event.x, event.y) != "cell":
            return
        row = self.tree.identify_row(event.y)
        if not row:
            return
        if self.tree.identify_column(event.x) == "#1":
            self.checked[row] = not self.checked.get(row, False)
            self._refresh_row(row)

    def _set_all(self, v: bool):
        for row in self.tree.get_children():
            self.checked[row] = v
            self._refresh_row(row)

    def _refresh_row(self, row):
        vals = list(self.tree.item(row, "values"))
        vals[0] = "[x]" if self.checked.get(row) else "[ ]"
        self.tree.item(row, values=vals)

    def _scan(self):
        folder = self.folder_var.get().strip()
        if not Path(folder).is_dir():
            ui.warn(self, "文件夹不可达", folder)
            return
        try:
            items = mi.scan_folder(Path(folder))
            goods = mi.resolve_goods(items)
            mi.annotate(items, goods)
        except Exception as exc:  # noqa: BLE001
            ui.error(self, "扫描失败", str(exc))
            return
        self.items = items
        self.tree.delete(*self.tree.get_children())
        self.checked = {}
        for it in items:
            e = it.goods
            row = self.tree.insert("", "end", values=(
                "[x]" if it.hit else "[ ]",
                it.name, it.kuanhao or "-",
                e.get("光合商品ID") or "-",
                e.get("抖音商品ID") or "-",
                ("正常" if it.hit else it.note)[:120],
            ))
            self.checked[row] = it.hit
        hit = sum(1 for i in items if i.hit)
        self._say(f"扫描到 {len(items)} 个视频，{len({i.kuanhao for i in items})} 个款号；"
                  f"其中 {hit} 个能查到商品，{len(items) - hit} 个缺商品主数据")

    def _refresh_catalog(self):
        if self.running:
            return
        self.running = True
        self.btn_run.state(["disabled"])
        self.progress["value"] = 0
        threading.Thread(target=self._catalog_worker, daemon=True).start()

    def _catalog_worker(self):
        try:
            n = mi.refresh_catalog(progress=lambda t: self.q.put(("progress", (0, t))),
                                  log=lambda m: self.q.put(("log", m)))
            self.q.put(("log", f"抖店目录刷新完成，共 {n} 条"))
            self.q.put(("progress", (100, "完成")))
        except Exception as exc:  # noqa: BLE001
            self.q.put(("error", exc))
        finally:
            self.q.put(("done", None))

    def _start(self):
        if self.running:
            return
        picked = [it for row, it in zip(self.tree.get_children(), self.items)
                  if self.checked.get(row)]
        if not picked:
            ui.warn(self, "没选", "请至少勾选一个视频")
            return
        self.running = True
        self.btn_run.state(["disabled"])
        self.progress["value"] = 0
        # Tk 变量必须在**主线程**读。工作线程里读 BooleanVar 会抛
        # "RuntimeError: main thread is not in main loop"（无头演练时必现）。
        with_image = bool(self.img_var.get())
        with_ai = bool(self.ai_var.get())
        threading.Thread(target=self._worker, args=(picked, with_image, with_ai),
                         daemon=True).start()

    def _worker(self, items, with_image: bool, with_ai: bool):
        try:
            self.q.put(("log", f"开始导入 {len(items)} 行…"))
            res = mi.import_items(items, dry_run=False)
            self.q.put(("log", f"新建 {res['created']} 行，更新 {len(res['updates'])} 行"))
            if with_image:
                need = {rid: it.kuanhao for rid, it in res["updates"]}
                for rid, it in zip(res.get("new_aligned", []), res["plan"]):
                    if rid:
                        need[rid] = it.kuanhao
                shim_ok, shim_msg = mi.shim_status()
                if not shim_ok:
                    self.q.put(("log", f"⚠ 跳过主图上传：{shim_msg}"))
                pics = mi.catalog_pics(
                    log=lambda m: self.q.put(("log", "  " + str(m))),
                    progress=lambda p, msg: self.q.put(("progress", (min(p, 4), msg))))
                if not pics:
                    self.q.put(("log", "⚠ 没有拿到抖店目录（主图一个都没有）。"
                                          "请先点【登录抖店（扫码）】，再点【刷新抖店目录】。"))
                elif shim_ok:
                    cache = {}
                    ok = 0
                    no_pic = 0
                    for i, (rid, kh) in enumerate(need.items(), 1):
                        if kh not in cache:
                            cache[kh] = mi.download_pic(kh, pics.get(kh, ""))
                        p = cache[kh]
                        if p is None:
                            no_pic += 1
                            if no_pic <= 5:
                                self.q.put(("log", f"  ! 款号 {kh} 在抖店目录里没有主图（跳过）"))
                        elif mi.attach_pic(rid, p):
                            ok += 1
                        else:
                            self.q.put(("log", f"  ! 上传失败 recordId={rid} 款号={kh}"))
                        self.q.put(("progress", (5 + int(85 * i / max(len(need), 1)),
                                                f"上传主图 {i}/{len(need)}")))
                    self.q.put(("log", f"主图已上传 {ok}/{len(need)} 行"
                                      + (f"（{no_pic} 行款号在抖店目录里没主图）" if no_pic else "")))
            if with_ai:
                ids = list(res["new_ids"]) + [rid for rid, _ in res["updates"]]
                shim_ok, shim_msg = mi.shim_status()
                if not shim_ok:
                    self.q.put(("log", f"⚠ 跳过 AI 生成：{shim_msg}"))
                else:
                    self.q.put(("log", f"跑 AI 生成（{len(ids)} 行）…"))
                    self.q.put(("progress", (92, "AI 生成中…")))
                    self.q.put(("log", "  " + ("OK" if mi.run_ai(ids)
                                            else "失败，可在表里手动点「生成」")))
            self.q.put(("progress", (100, "完成")))
            self.q.put(("done", None))
        except Exception as exc:  # noqa: BLE001
            self.q.put(("log", f"❌ {type(exc).__name__}: {exc}"))
            self.q.put(("error", exc))

    def _say(self, text: str):
        self.q.put(("log", text))

    def _poll(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.log.insert("end", str(payload) + "\n")
                    self.log.see("end")
                elif kind == "progress":
                    pct, msg = payload
                    self.progress["value"] = pct
                    self.status_var.set(f"{pct}%  {msg}")
                elif kind == "done":
                    self.running = False
                    self.btn_run.state(["!disabled"])
                elif kind == "error":
                    self.running = False
                    self.btn_run.state(["!disabled"])
                    ui.error(self, "操作失败", str(payload))
        except queue.Empty:
            pass
        self.after(120, self._poll)
