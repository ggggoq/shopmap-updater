"""配置与路径解析。

设计要点：
- **默认即用**：内置了对应表的 ID，直接跑就能连上。
- **便携可改**：可执行文件旁放一个 `settings.json` 就能覆盖（换表、换路径），
  整个文件夹拷到别的电脑不用改代码。
- **可写目录**：冻结后的 exe 把数据/日志写在 exe 旁（便携），
  目录不可写时自动退回 %LOCALAPPDATA%。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

# ---------- 内置默认 ----------
DEFAULT_BASE_ID = "2Amq4vjg89ya0wz4TYp29R5483kdP0wQ"
DEFAULT_MAP_TABLE_ID = "ogdbxPX"
DEFAULT_MAIN_TABLE_ID = "hERWDMS"
DEFAULT_MAP_FIELD = {
    "标题": "6FLlDpk",
    "款号": "DFpmyvl",
    "光合商品ID": "vordqo8",
    "抖音商品ID": "S61vw3q",
    "商品标题": "2NiJRTV",
    "小黄车标题": "0f50kgu",
    "多ID区分依据": "lMK6tZj",
}
# 分发主表（素材导入器写这张表）
DEFAULT_MAIN_FIELD = {
    "视频路径": "87a37pN",
    "商品货号": "H6MH3qb",
    "光合商品ID": "WLOCcvA",
    "抖音商品编号": "eg5fbpR",
    "抖音小黄车标题": "nrAMMvb",
    "图片": "hzJ8Oet",
    "标题": "LsSaxYt",
    "正文": "I6Cq5hg",
    "话题": "NyktetI",
    "光合失败原因": "6brCzUF",
    "抖音失败原因": "febmFzE",
    "小红书失败原因": "gBrqZQQ",
}


def app_dir() -> Path:
    """程序所在目录（冻结后是 exe 所在目录，未冻结是项目根）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _writable(p: Path) -> bool:
    try:
        p.mkdir(parents=True, exist_ok=True)
        probe = p / ".write_test"
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
        return True
    except Exception:
        return False


def work_dir() -> Path:
    """可写的工作目录：优先 exe 旁，其次 %LOCALAPPDATA%\\ShopMapUpdater。"""
    cand = app_dir() / "data"
    if _writable(cand):
        return cand
    fallback = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "ShopMapUpdater" / "data"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def log_dir() -> Path:
    d = work_dir().parent / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load_settings() -> dict:
    p = app_dir() / "settings.json"
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


_SETTINGS = _load_settings()

BASE_ID = _SETTINGS.get("base_id", DEFAULT_BASE_ID)
MAP_TABLE_ID = _SETTINGS.get("map_table_id", DEFAULT_MAP_TABLE_ID)
MAIN_TABLE_ID = _SETTINGS.get("main_table_id", DEFAULT_MAIN_TABLE_ID)
MAP_FIELD = dict(DEFAULT_MAP_FIELD)
MAP_FIELD.update(_SETTINGS.get("map_field", {}))
MAIN_FIELD = dict(DEFAULT_MAIN_FIELD)
MAIN_FIELD.update(_SETTINGS.get("main_field", {}))

# 淘宝源表：可用 settings.json 指定；否则用界面里选的（存到 state.json）
DEFAULT_TAOBAO_XLSX = _SETTINGS.get("taobao_xlsx", "")

MANUAL_PREFIX = "人工指定"


# ---------- dws 命令行 ----------
def dws_binary() -> str | None:
    """找钉钉命令行（千问办公客户端自带 dws.exe）。找不到返回 None。"""
    explicit = os.environ.get("DWS_EXE", "")
    cands = [
        explicit,
        str(Path(os.environ.get("LOCALAPPDATA", "")) / "dws" / "bin" / "dws.exe"),
    ]
    for c in cands:
        if c and Path(c).is_file():
            return c
    found = shutil.which("dws.exe") or shutil.which("dws")
    return found


# ---------- 浏览器运行时 ----------
def _chromium_candidates() -> list[Path]:
    out: list[Path] = []
    # 1) exe 旁的 browser 目录（Release 里可以另附一份 chromium 压缩包）
    out += sorted((app_dir() / "browser").glob("chromium-*/chrome-win64/chrome.exe"))
    # 2) patchright/playwright 默认安装位置
    local = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    out += sorted((local / "ms-playwright").glob("chromium-*/chrome-win64/chrome.exe"))
    # 3) 环境变量指定
    env_path = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env_path and env_path != "0":
        out += sorted(Path(env_path).glob("chromium-*/chrome-win64/chrome.exe"))
    return out


def chromium_path() -> str | None:
    c = _chromium_candidates()
    return str(c[0]) if c else None


def install_chromium(log=print) -> bool:
    """调用 patchright 自带的安装器下载 Chromium 运行时。

    冻结后的 exe 里 patchright 的 node 驱动是打包进去的，
    直接调它的 __main__ 即可，效果等同 `patchright install chromium`。
    """
    try:
        import patchright.__main__ as pm
        import subprocess
        from patchright._impl._driver import compute_driver_executable, get_driver_env
        exe, cli = compute_driver_executable()
        log("正在下载浏览器运行时（首次约 150MB）…")
        r = subprocess.run([exe, cli, "install", "chromium"], env=get_driver_env())
        return r.returncode == 0
    except Exception as exc:  # noqa: BLE001
        log(f"自动安装浏览器失败：{exc}")
        return False
