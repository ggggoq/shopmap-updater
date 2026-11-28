"""PyInstaller hook for patchright。

patchright 自带的 hook 文件名是 hook-playwright.*，PyInstaller 按**模块名**匹配，
所以对 patchright 不生效 —— 结果就是 node 驱动（~100MB）没被打进 exe，
运行时报找不到 driver。

这里补一份同名规则的 hook，逻辑与 patchright 自带的完全一致：
收集 patchright 包的全部数据文件（含 driver/node.exe 与 driver/package）。
"""
from PyInstaller.utils.hooks import collect_data_files

datas = collect_data_files("patchright")
