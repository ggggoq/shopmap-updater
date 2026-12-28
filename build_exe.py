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
    "matplotlib", "numpy", "pandas", "scipy",
    "pytest", "IPython", "notebook", "torch",
    "multi_platform_auto_upload",
]
HIDDEN = [
    "shopmap.lifecycle", "shopmap.process_state", "shopmap.windows_tray",
    "shopmap.owned_process", "shopmap.runlog", "shopmap.publish.recheck",
    "shopmap.software_update", "shopmap.update_notice",
    "shopmap.launcher", "shopmap.app", "shopmap.theme",
    "shopmap.gui", "shopmap.importer_gui", "shopmap.datepicker",
    "shopmap.updater", "shopmap.map_client", "shopmap.catalog",
    "shopmap.shop_login", "shopmap.dws_client", "shopmap.settings",
    "shopmap.material_importer", "shopmap.media_probe",
    # 发布执行（③ 页签）
    "shopmap.publish_gui",
    "shopmap.publish.executor", "shopmap.publish.platforms",
    "shopmap.publish.mpau_runner", "shopmap.publish.guanghe_lookup",
    "shopmap.publish.goods_resolver", "shopmap.publish.doudian_hangche",
    "shopmap.publish.rowstore", "shopmap.publish.login",
    "shopmap.publish.schedule", "shopmap.publish.batch", "shopmap.thumbs", "shopmap.activity", "shopmap.ailabel", "shopmap.batchlog", "shopmap.env_check", "shopmap.content_review", "shopmap.review_gui",
    "PIL.Image", "PIL.ImageDraw", "PIL.ImageFile", "PIL.JpegImagePlugin", "PIL.PngImagePlugin", "PIL._imaging",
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


def source_fingerprint() -> dict[str, str]:
    """所有 shopmap 源文件的 sha256。

    用来发现「构建期间有人改了源码」——两个任务共用同一个源码目录时，
    很容易把对方**写到一半**的文件打进 exe（实测踩过：
    app.py 里的方法定义还没写完就被 PyInstaller 读走，
    产物启动即崩 AttributeError: '_home_check_tmall'）。
    """
    import hashlib

    out: dict[str, str] = {}
    for p in sorted((ROOT / "shopmap").rglob("*.py")):
        try:
            out[str(p.relative_to(ROOT))] = hashlib.sha256(p.read_bytes()).hexdigest()
        except OSError:
            continue
    return out


def preflight() -> int:
    """打包前先编译 + 导入一遍。

    实测踩过：PyInstaller 只把源码收进包里，**不导入**，
    所以 IndentationError / ImportError 能一路混进 exe —— 产物是坏的，
    而构建却报「成功」。所以这里先自己 import 一遍，
    保证「构建成功」= 「产物真的能启动」。
    """
    import compileall
    import importlib

    ok = compileall.compile_dir(str(ROOT / "shopmap"), quiet=1, force=True)
    if not ok:
        print("❌ shopmap 包有语法错误，先修再打包")
        return 2
    for mod in ("shopmap.app", "shopmap.launcher", "shopmap.publish_gui",
                "shopmap.publish.executor", "shopmap.publish.platforms",
                "shopmap.media_probe"):
        try:
            importlib.import_module(mod)
        except Exception as exc:  # noqa: BLE001
            print(f"❌ {mod} 导入失败：{type(exc).__name__}: {exc}")
            return 2
    print("✅ 预检通过（语法 + 导入）")
    return 0


def build() -> int:
    rc = preflight()
    if rc:
        return rc
    before = source_fingerprint()
    driver = patchright_driver_dir()
    if not (driver / "node.exe").is_file():
        print(f"❌ 找不到浏览器驱动：{driver / 'node.exe'}")
        return 2
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--onefile", "--windowed",             # 单文件、不带控制台窗口
        "--noupx",                             # 关闭 UPX 压缩，降低杀软启发式误报
        "--manifest", str(ROOT / "assets" / "app.manifest"),
        "--name", NAME,
        "--distpath", str(ROOT / "dist"),
        "--workpath", str(ROOT / "build"),
        "--specpath", str(ROOT),
        # hidden-import / exclude-module 必须**每个一条**地传。
        # 之前用 ",".join(...) 拼成一条字符串，PyInstaller 会把它当成
        # 一个不存在的模块名 → 整份清单静默失效（theme 就是这么补进去的）。
        "--additional-hooks-dir", str(ROOT / "hooks"),
        # node 驱动是二进制，collect_data_files 不收，必须显式加
        # 注意 PyInstaller 6 的写法是 --add-data=SOURCE:DEST（Windows 用分号分隔）
        "--add-data", f"{driver}:patchright\\driver",
        "--collect-all", "openpyxl",
    ]
    # 应用图标：有 assets/app.ico 就用它（同时打进包内，运行时设窗口图标）
    icon = ROOT / "assets" / "app.ico"
    if icon.is_file():
        cmd += ["--icon", str(icon)]
        cmd += ["--add-data", f"{icon}:assets"]
        print(f"图标：{icon}")
    else:
        print("图标：（未找到 assets/app.ico，用默认图标）")
    for mod in HIDDEN:
        cmd += ["--hidden-import", mod]
    for mod in EXCLUDES:
        cmd += ["--exclude-module", mod]
    entry = ROOT / "main.py"
    cmd.append(str(entry))
    print(" ".join(cmd[:8]), "…")
    rc = subprocess.run(cmd, cwd=str(ROOT)).returncode
    if rc:
        return rc

    # 构建期间源码被改过 → 产物不可信，直接判失败（宁可不出 exe，也不要出坏的）
    after = source_fingerprint()
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    if changed:
        print("\n❌ 构建期间源码被改动过，本次产物不可信，请等对方改完再重新构建：")
        for k in changed:
            print("   ", k)
        return 3
    print("✅ 构建期间源码未被改动（指纹一致）")
    return 0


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
