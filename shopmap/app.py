"""一键分发工具 —— 主窗口。

三个页签串起完整流程：
    ① 对照表自动更新：抓抖店目录 + 读淘宝源表 → 增量维护「商品对应表」
    ② 素材批量导入：扫描素材文件夹 → 按款号查对应表 → 写入分发主表（路径/商品ID/主图/AI文案）
    ③ 发布执行：读主表 → 点名行与平台 → 直接调 mpau 发布（不再经表格按钮 + 监听器）

顺序建议：先跑①把商品主数据补齐，再跑②把素材变成可发布的行，最后在③里发布。
（②会自动跳过在①里还没补齐的款号，并在「失败原因」列标【请更新商品对照表】。）
"""
from __future__ import annotations

import sys
import tkinter as tk
from tkinter import ttk

from .gui import UpdaterPanel
from .importer_gui import ImporterPanel
from .publish_gui import PublishPanel


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("一键分发工具 · 商品对照表 + 素材导入 + 发布")
        self.geometry("1180x860")
        self.minsize(980, 700)

        head = ttk.Label(self, text=(
            "① 对照表自动更新 → ② 素材批量导入 → ③ 发布执行（点【发布选中的】即授权发布）"))
        head.grid(row=0, column=0, sticky="w", padx=12, pady=(10, 4))

        nb = ttk.Notebook(self)
        nb.grid(row=1, column=0, sticky="nsew", padx=8, pady=4)
        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)

        self.tab_map = UpdaterPanel(nb)
        nb.add(self.tab_map, text="① 对照表自动更新")
        self.tab_import = ImporterPanel(nb)
        nb.add(self.tab_import, text="② 素材批量导入")
        self.tab_publish = PublishPanel(nb)
        nb.add(self.tab_publish, text="③ 发布执行")

        foot = ttk.Label(self, text=(
            "商品ID 只认「商品对应表」，查不到就拒绝发布并在表里标【请更新商品对照表】；"
            "视频路径、商品ID、主图、标题/正文/话题均可自动填入；发布在③页签里点按钮执行"))
        foot.grid(row=2, column=0, sticky="w", padx=12, pady=(4, 10))



if __name__ == "__main__":
    App().mainloop()
