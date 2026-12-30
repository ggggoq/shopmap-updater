"""程序入口（顶层脚本）。

为什么要有这一层：PyInstaller 冻结时会把入口脚本当成 `__main__` 执行，
此时它**不在任何包里**，所以 shopmap 内部用相对导入（from . import ...）会报
"attempted relative import with no known parent package"。
用顶层脚本 `from shopmap.launcher import main` 导入，shopmap 就以包的身份加载，相对导入正常。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime
import faulthandler
import multiprocessing
import os
from pathlib import Path
import sys
import threading
import traceback

_DEVNULL_STREAMS: list = []
_FAULT_LOG_FH = None
_CRASH_LOG_KEEP = 20
_HEADLESS_CLI_FLAGS = (
    "--headless",
    "--gui-run",
    "--selftest",
    "--recheck-tmall",
    "--install-tmall-recheck",
    "--apply-update",
    "--schedule-batch",
    "--update",
    "--import-materials",
    "--publish",
)


def _local_logs_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or str(Path.home()))
    return base / "ShopMap" / "logs"


def _truncate_utf8_tail(raw: bytes) -> bytes:
    half = raw[len(raw) // 2:]
    nl = half.find(b"\n")
    if nl >= 0:
        kept = half[nl + 1:]
    else:
        idx = 0
        n = len(half)
        while idx < n and (half[idx] & 0xC0) == 0x80:
            idx += 1
        kept = half[idx:]
    return kept.decode("utf-8", errors="ignore").encode("utf-8")


def _ensure_stdio() -> None:
    """PyInstaller --windowed 下 stdout/stderr 为 None，仅在为 None 时兜底到 os.devnull。"""
    if sys.stdout is None:
        stream = open(os.devnull, "w", encoding="utf-8", errors="replace")
        _DEVNULL_STREAMS.append(stream)
        sys.stdout = stream
    if sys.stderr is None:
        stream = open(os.devnull, "w", encoding="utf-8", errors="replace")
        _DEVNULL_STREAMS.append(stream)
        sys.stderr = stream


def _enable_faulthandler(logs_dir: Path | None = None) -> Path | None:
    """启用 C 层崩溃堆栈捕获到 %LOCALAPPDATA%\\ShopMap\\logs\\native_crash.log。"""
    global _FAULT_LOG_FH
    try:
        root = logs_dir if logs_dir is not None else _local_logs_dir()
        root.mkdir(parents=True, exist_ok=True)
        path = root / "native_crash.log"
        if path.is_file():
            try:
                if path.stat().st_size > 2 * 1024 * 1024:
                    raw = path.read_bytes()
                    path.write_bytes(_truncate_utf8_tail(raw))
            except OSError:
                pass
        fh = path.open("a", encoding="utf-8", errors="replace")
        if _FAULT_LOG_FH is not None and _FAULT_LOG_FH is not fh:
            try:
                faulthandler.disable()
            except Exception:
                pass
            try:
                _FAULT_LOG_FH.close()
            except Exception:
                pass
        _FAULT_LOG_FH = fh
        faulthandler.enable(file=fh, all_threads=True)
        return path
    except Exception:
        return None


def _is_headless_argv(argv: list[str] | None = None) -> bool:
    if os.environ.get("SHOPMAP_HEADLESS") == "1":
        return True
    args = sys.argv if argv is None else argv
    return any(flag in args for flag in _HEADLESS_CLI_FLAGS)


def _write_entry_crash(title: str, text: str) -> Path | None:
    try:
        root = _local_logs_dir()
        root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        base = f"crash_{stamp}_{os.getpid()}"
        target = root / f"{base}.log"
        seq = 1
        while target.exists() and seq < 100:
            target = root / f"{base}_{seq}.log"
            seq += 1
        payload = (
            f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"PID：{os.getpid()}\n"
            f"标题：{title}\n"
            f"{'-' * 60}\n"
            f"{text}\n"
        )
        target.write_text(payload, encoding="utf-8", errors="replace")
        files = sorted(
            root.glob("crash_*.log"),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
            reverse=True,
        )
        for old in files[_CRASH_LOG_KEEP:]:
            try:
                old.unlink(missing_ok=True)
            except OSError:
                pass
        return target
    except Exception:
        return None


def _entry_fatal(title: str, text: str, *, argv: list[str] | None = None) -> None:
    launcher = sys.modules.get("shopmap.launcher")
    if launcher is not None and hasattr(launcher, "_fatal"):
        try:
            launcher._fatal(title, text, argv=argv)
            return
        except Exception:
            pass
    saved = _write_entry_crash(title, text)
    display = f"{text}\n\n崩溃日志已保存：{saved}" if saved is not None else text
    if os.name == "nt" and not _is_headless_argv(argv):
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.MessageBoxW.argtypes = (
                wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT,
            )
            user32.MessageBoxW.restype = ctypes.c_int
            user32.MessageBoxW(None, display, title, 0x10)
            return
        except Exception:
            pass
    try:
        if sys.stderr is not None:
            sys.stderr.write(f"[{title}] {display}\n")
            sys.stderr.flush()
    except Exception:
        pass


def _install_exception_hooks(argv: list[str] | None = None) -> None:
    def _sys_excepthook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, (SystemExit, KeyboardInterrupt)):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        tb = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        _entry_fatal("程序发生未处理异常", f"{exc_type.__name__}: {exc_value}\n\n{tb[-2000:]}", argv=argv)
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    def _thread_excepthook(args):
        if isinstance(args.exc_value, (SystemExit, KeyboardInterrupt)):
            return
        tb = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
        _write_entry_crash(
            f"后台线程未处理异常({getattr(args.thread, 'name', 'unknown')})",
            f"{args.exc_type.__name__}: {args.exc_value}\n\n{tb[-2000:]}",
        )
        try:
            from shopmap import diag
            diag.report_hint("后台线程未处理异常", args.exc_value)
        except Exception:
            pass
        threading.__excepthook__(args)

    sys.excepthook = _sys_excepthook
    threading.excepthook = _thread_excepthook


def _maybe_apply_update(argv: list[str]) -> int | None:
    if len(argv) >= 3 and argv[1] == "--apply-update":
        from shopmap.software_update import apply_update_cli
        return apply_update_cli(argv[2])
    return None


def run_entry(argv: list[str] | None = None) -> int:
    args = list(sys.argv) if argv is None else list(argv)
    try:
        try:
            _ensure_stdio()
        except Exception:
            pass
        _enable_faulthandler()
        try:
            _install_exception_hooks(args)
        except Exception:
            pass
        rc = _maybe_apply_update(args)
        if rc is not None:
            return rc
        from shopmap.launcher import main
        return main(args)
    except BaseException as exc:  # noqa: BLE001
        if isinstance(exc, (SystemExit, KeyboardInterrupt)):
            raise
        tb = traceback.format_exc()
        _entry_fatal("程序启动失败", f"{type(exc).__name__}: {exc}\n\n{tb[-2000:]}", argv=args)
        return 1


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(run_entry(sys.argv))
