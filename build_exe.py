"""打包成单个 exe（PyInstaller）。

用法：
    python build_exe.py            # 构建，产物在 dist/
    python build_exe.py --clean    # 先清干净再构建

要点：
- patchright 自带 PyInstaller hook，node 驱动会被一起打包（这是体积的大头）。
- 浏览器运行时（Chromium）**不进 exe**：太大（~150MB），单独作为 Release 附件，
  或让程序首次运行时自动下载。
- 绝不把 cookie / 登录态 / 业务数据打进包里。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
NAME = "一键分发工具"

# 这些名字一旦被打进去可能带出敏感数据，明确排除
EXCLUDES = [
    "playwright",          # 只用 patchright
    "matplotlib", "numpy", "PIL", "pandas", "scipy",
    "pytest", "IPython", "notebook", "torch",
    "multi_platform_auto_upload",
]
HIDDEN = [
    "shopmap.launcher", "shopmap.app", "shopmap.gui", "shopmap.importer_gui",
    "shopmap.updater", "shopmap.map_client", "shopmap.catalog",
    "shopmap.shop_login", "shopmap.dws_client", "shopmap.settings",
    "shopmap.material_importer",
    # 发布执行（③ 页签）
    "shopmap.publish_gui",
    "shopmap.publish.executor", "shopmap.publish.platforms",
    "shopmap.publish.mpau_runner", "shopmap.publish.guanghe_lookup",
    "shopmap.publish.goods_resolver", "shopmap.publish.doudian_hangche",
    "shopmap.publish.rowstore", "shopmap.publish.login",
    "patchright.async_api", "patchright.sync_api", "patchright._impl._driver",
    "openpyxl", "openpyxl.cell._writer",
    "tkinter", "tkinter.filedialog", "tkinter.messagebox",
    "tkinter.ttk", "tkinter.scrolledtext",
]


def clean() -> None:
    for d in ("build", "dist"):
        p = ROOT / d
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
    spec = ROOT / f"{NAME}.spec"
    if spec.exists():
        spec.unlink()


def patchright_driver_dir() -> Path:
    """定位 patchright 的 driver 目录（含 node.exe，~94MB）。

    必须显式作为 data 打包：collect_data_files 不会收 .exe，
    而没有 node 驱动，冻结后的程序无法启动浏览器。
    """
    import patchright
    return Path(patchright.__file__).resolve().parent / "driver"


def build() -> int:
    driver = patchright_driver_dir()
    if not (driver / "node.exe").is_file():
        print(f"❌ 找不到浏览器驱动：{driver / 'node.exe'}")
        return 2
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--onefile", "--windowed",             # 单文件、不带控制台窗口
        "--name", NAME,
        "--distpath", str(ROOT / "dist"),
        "--workpath", str(ROOT / "build"),
        "--specpath", str(ROOT),
        "--hidden-import", ",".join(HIDDEN),
        "--exclude-module", ",".join(EXCLUDES),
        # patchright 自带的 hook 文件名按 playwright 命名，对 patchright 不生效，
        # 必须用自己的 hook 目录把 driver/package 打进去
        "--additional-hooks-dir", str(ROOT / "hooks"),
        # node 驱动是二进制，collect_data_files 不收，必须显式加
        # 注意 PyInstaller 6 的写法是 --add-data=SOURCE:DEST（Windows 用分号分隔）
        "--add-data", f"{driver}:patchright\\driver",
        "--collect-all", "openpyxl",
    ]
    entry = ROOT / "main.py"
    cmd.append(str(entry))
    print(" ".join(cmd[:8]), "…")
    return subprocess.run(cmd, cwd=str(ROOT)).returncode


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--clean", action="store_true")
    a = ap.parse_args()
    if a.clean:
        clean()
    rc = build()
    exe = ROOT / "dist" / f"{NAME}.exe"
    if rc == 0 and exe.is_file():
        print(f"\n✅ 构建完成：{exe}  ({exe.stat().st_size / 1024 / 1024:.1f} MB)")
        return 0
    print(f"\n❌ 构建失败 rc={rc}")
    return rc or 1


if __name__ == "__main__":
    sys.exit(main())
