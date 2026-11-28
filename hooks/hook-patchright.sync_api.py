"""PyInstaller hook for patchright（同步 API 版本）。

见 hook-patchright.async_api.py 的说明：patchright 自带的 hook 文件名按 playwright 命名，
对 patchright 模块不生效，需要补一份。
"""
from PyInstaller.utils.hooks import collect_data_files

datas = collect_data_files("patchright")
