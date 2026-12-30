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
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

# Windows：子进程一律不给它开控制台窗口。
#
# 本程序是 --windowed 打包的（自己没有控制台）。子进程如果是控制台程序
# （dws.exe / dws.cmd→cmd.exe / mpau.exe / ffmpeg.exe / node.exe），
# 不显式加 CREATE_NO_WINDOW 就会各自开一个控制台窗口；
# 用户的默认终端是 Windows Terminal 时，表现就是**每调一次 dws 就跳出一个 Terminal tab**，
# 严重影响手头其它工作。所以这里统一带上这个标志。
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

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
    # ---- 以下为发布侧要用的列（2026-11-26 实测回执）----
    "排序": "01ZM8y7",
    "活动关键词": "Lm1I41q",
    "定时发布": "uT7P18n",
    "发布状态": "9kTdPxl",      # = 光合的状态列
    "款号": "qGY11xs",          # 旧列，与「商品货号」并存，取先有值的
    "商品名称": "fGB9iAt",
    "抖音商品链接": "02P3QAT",
    "抖音商品短标题": "ZQK5ugP",
    "作品链接": "IdEaVpO",
    "作品id": "N2gwvO2",
    "光合账号": "AgQUJHN",
    "抖音账号": "DK7ysd8",
    "小红书账号": "TLyHQkO",
    "光合AI标注": "lMQs9aa",
    "抖音AI标注": "Fpy8SVu",
    "小红书AI标注": "Y9GonR4",
}

# 每个平台在主表里的列：状态 / 作品id / 失败原因 / 作品链接 / AI标注
DEFAULT_PLATFORM_FIELD = {
    "tmall": {"label": "光合", "status": "9kTdPxl", "workid": "N2gwvO2",
              "fail": "6brCzUF", "link": "IdEaVpO", "decl": "lMQs9aa"},
    "douyin": {"label": "抖音", "status": "7OEEzyM", "workid": "HZMoevJ",
               "fail": "febmFzE", "link": None, "decl": "Fpy8SVu"},
    "xiaohongshu": {"label": "小红书", "status": "Gpy5V6T", "workid": "Fv3fGuI",
                    "fail": "gBrqZQQ", "link": None, "decl": "Y9GonR4"},
}


def app_dir() -> Path:
    """程序所在目录（冻结后是 exe 所在目录，未冻结是项目根）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


_WORK_DIR_LOCK = threading.Lock()
_WORK_DIR_CACHE: dict[tuple[str, str], Path] = {}


def reset_work_dir_cache() -> None:
    """清空 work_dir() 进程内缓存（供测试或环境切换后调用）。"""
    with _WORK_DIR_LOCK:
        _WORK_DIR_CACHE.clear()


def _writable(p: Path) -> bool:
    probe_path: Path | None = None
    try:
        p.mkdir(parents=True, exist_ok=True)
        # 多个下载线程/程序实例可同时探测目录，不共享同一个临时文件。
        with tempfile.NamedTemporaryFile(dir=p, prefix=".write_test-", delete=False) as probe:
            probe_path = Path(probe.name)
            probe.write(b"x")
    except Exception:
        if probe_path is not None:
            try:
                probe_path.unlink(missing_ok=True)
            except OSError:
                pass
        return False
    # 360 等杀软实时扫描可能短暂占用新创建的探测文件，删除遇 PermissionError 短重试 3 次。
    for attempt in range(3):
        try:
            probe_path.unlink(missing_ok=True)
            break
        except PermissionError:
            if attempt < 2:
                time.sleep(0.04)
        except OSError:
            break
    return True


def work_dir() -> Path:
    """可写的工作目录：优先 exe 旁，其次 %LOCALAPPDATA%\\ShopMapUpdater（进程内按基路径串行缓存）。"""
    base_app = app_dir()
    local_env = os.environ.get("LOCALAPPDATA", "")
    key = (str(base_app), local_env)
    with _WORK_DIR_LOCK:
        cached = _WORK_DIR_CACHE.get(key)
        if cached is not None:
            return cached
        cand = base_app / "data"
        if _writable(cand):
            chosen = cand
        else:
            fallback = Path(local_env or str(Path.home())) / "ShopMapUpdater" / "data"
            fallback.mkdir(parents=True, exist_ok=True)
            chosen = fallback
        _WORK_DIR_CACHE[key] = chosen
        return chosen


work_dir.cache_clear = reset_work_dir_cache  # type: ignore[attr-defined]


def log_dir() -> Path:
    d = work_dir().parent / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load_settings() -> dict:
    try:
        p = app_dir() / "settings.json"
        if not p.is_file():
            return {}
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _str_setting(src: dict, key: str, default: str = "") -> str:
    val = src.get(key)
    return val if isinstance(val, str) and val.strip() else default


def _load_update_mirror(settings_dict: dict | None = None) -> str:
    src = settings_dict if isinstance(settings_dict, dict) else {}
    mirror = src.get("update_mirror", "")
    if isinstance(mirror, str) and mirror.strip():
        return mirror.strip()
    try:
        return (app_dir() / "office-update-source.txt").read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeDecodeError):
        return ""


_SETTINGS = _load_settings()

# 办公室安装会单独记录 UNC 路径，不改写业务配置。
UPDATE_MIRROR = _load_update_mirror(_SETTINGS)

BASE_ID = _str_setting(_SETTINGS, "base_id", DEFAULT_BASE_ID)
MAP_TABLE_ID = _str_setting(_SETTINGS, "map_table_id", DEFAULT_MAP_TABLE_ID)
MAIN_TABLE_ID = _str_setting(_SETTINGS, "main_table_id", DEFAULT_MAIN_TABLE_ID)
VIEW_ID = _str_setting(_SETTINGS, "view_id", "qvGDAH2")
MAP_FIELD = dict(DEFAULT_MAP_FIELD)
if isinstance(_SETTINGS.get("map_field"), dict):
    MAP_FIELD.update(_SETTINGS["map_field"])
MAIN_FIELD = dict(DEFAULT_MAIN_FIELD)
if isinstance(_SETTINGS.get("main_field"), dict):
    MAIN_FIELD.update(_SETTINGS["main_field"])
PLATFORM_FIELD = {k: dict(v) for k, v in DEFAULT_PLATFORM_FIELD.items()}
if isinstance(_SETTINGS.get("platform_field"), dict):
    for _k, _v in _SETTINGS["platform_field"].items():
        if isinstance(_v, dict):
            PLATFORM_FIELD.setdefault(_k, {}).update(_v)

# 淘宝源表：可用 settings.json 指定；否则用界面里选的（存到 state.json）
DEFAULT_TAOBAO_XLSX = _str_setting(_SETTINGS, "taobao_xlsx", "")

DISABLED_PLATFORMS = {"xiaohongshu"}
# 封禁原因会显示在发布清单和日志里，说清楚是「主动停用」而不是「出错」
DISABLED_REASON = {
    "xiaohongshu": "小红书自动发布已封禁（2026-11-30 起改为手动发布），程序不发小红书",
}

MANUAL_PREFIX = "人工指定"


# ---------- dws 命令行 ----------
_BUNDLED_DWS_LOCK = threading.Lock()
_BUNDLED_DWS_CACHE: dict[tuple[str, int], bool] = {}


def _bundled_dws_capable(path: str, modified_ns: int) -> bool:
    """确认随包原生 bin\\dws.exe 可执行且具备所需能力（仅成功时落缓存，超时/失败不毒化）。"""
    key = (path, modified_ns)
    with _BUNDLED_DWS_LOCK:
        cached = _BUNDLED_DWS_CACHE.get(key)
    if cached is not None:
        return cached
    env = dict(os.environ)
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(k, None)
    env["NO_PROXY"] = "*"
    try:
        res = subprocess.run(
            [path, "aitable", "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
            env=env,
            creationflags=NO_WINDOW,
        )
        if res.returncode == 0:
            capable = all(
                flag in (res.stdout or b"") for flag in (b"+attachment-put", b"+field-run-ai")
            )
            with _BUNDLED_DWS_LOCK:
                if len(_BUNDLED_DWS_CACHE) >= 8:
                    _BUNDLED_DWS_CACHE.pop(next(iter(_BUNDLED_DWS_CACHE)))
                _BUNDLED_DWS_CACHE[key] = capable
            return capable
    except (OSError, subprocess.TimeoutExpired):
        pass
    return False


def _clear_bundled_dws_cache() -> None:
    with _BUNDLED_DWS_LOCK:
        _BUNDLED_DWS_CACHE.clear()


_bundled_dws_capable.cache_clear = _clear_bundled_dws_cache  # type: ignore[attr-defined]


def dws_binary() -> str | None:
    """找钉钉命令行：人工指定 DWS_EXE > 可用随包原生 bin\\dws.exe > 系统安装 > PATH。"""
    explicit = os.environ.get("DWS_EXE", "").strip()
    if explicit and Path(explicit).is_file():
        return explicit

    bundled_existing: list[str] = []
    for p in bundled_dws_paths():
        if p.is_file():
            s = str(p)
            bundled_existing.append(s)
            try:
                if _bundled_dws_capable(s, p.stat().st_mtime_ns):
                    return s
            except OSError:
                continue

    local_dws = str(Path(os.environ.get("LOCALAPPDATA", "")) / "dws" / "bin" / "dws.exe")
    if local_dws and Path(local_dws).is_file():
        return local_dws
    found = shutil.which("dws.exe") or shutil.which("dws")
    if found:
        return found
    return bundled_existing[0] if bundled_existing else None


def bundled_dws_paths() -> tuple[Path, Path]:
    root = app_dir()
    return root / "bin" / "dws.exe", root.parent / "bin" / "dws.exe"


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
        r = subprocess.run([exe, cli, "install", "chromium"], env=get_driver_env(),
                          creationflags=NO_WINDOW)
        return r.returncode == 0
    except Exception as exc:  # noqa: BLE001
        log(f"自动安装浏览器失败：{exc}")
        return False


# ---------- 发布侧的外部依赖（mpau / ffmpeg / cookie） ----------
# 这些都**不在** exe 里：mpau 是 Node CLI（带各平台账号 cookie），
# ffmpeg 用来把大视频压成 1080p。所以 exe 只是调用方，依赖必须先装好。

def _first_existing(cands: list[Path]) -> Path:
    for c in cands:
        if c.exists():
            return c
    return cands[0]


def mpau_dir() -> Path:
    """mpau（multi-platform-auto-upload）所在目录。

    候选顺序：settings.json → 环境变量 → exe 旁 → exe 的上级目录。
    最后一条覆盖"exe 放在 03 项目根目录、mpau 是它的兄弟目录"这种部署。
    """
    cands: list[Path] = []
    cfg_mpau = _str_setting(_SETTINGS, "mpau_dir")
    if cfg_mpau:
        cands.append(Path(cfg_mpau))
    if os.environ.get("MPAU_DIR"):
        cands.append(Path(os.environ["MPAU_DIR"]))
    cands.append(app_dir() / "multi-platform-auto-upload")
    cands.append(app_dir().parent / "multi-platform-auto-upload")
    return _first_existing(cands)


def mpau_exe() -> Path:
    return mpau_dir() / ".venv" / "Scripts" / "mpau.exe"


def mpau_prefix() -> list[str]:
    """优先用随修复包提供的便携 Python，其次使用本地创建的虚拟环境。"""
    root = mpau_dir()
    for py in (root / "runtime" / "python.exe", root / ".venv" / "Scripts" / "python.exe"):
        if py.is_file():
            return [str(py), "-X", "utf8", "-m", "mpau_cli"]
    return [str(mpau_exe())]


def mpau_cookie(platform: str, account: str = "main") -> Path:
    """mpau 的账号 cookie：cookies/<platform>_<账号名>.json。

    账号名可以含中文（实测 `xiaohongshu_馋嘴狗品质童装.json` 正常落盘），
    mpau 侧按同名规则拼路径，两边必须一致。
    """
    return mpau_dir() / "cookies" / f"{platform}_{account or 'main'}.json"


def ffmpeg_exe() -> Path:
    """ffmpeg（抖店/小红书上传大视频前压 1080p 用）。"""
    cands = [app_dir() / "bin" / "ffmpeg.exe", app_dir().parent / "bin" / "ffmpeg.exe"]
    cfg_ff = _str_setting(_SETTINGS, "ffmpeg")
    if cfg_ff:
        cands.insert(0, Path(cfg_ff))
    return _first_existing(cands)


def douyin_shop_cookie() -> Path:
    """抖店后台（挂车短视频）的登录态。"""
    return work_dir() / "shop_cookies" / "douyin_shop.json"
