"""仅运行关闭生命周期的聚焦检查并保存命令、退出码与完整日志。

本次按用户授权直接串行运行；仅包含本需求的导入、单测或 Windows 冒烟。
"""
from __future__ import annotations

import argparse
import ast
import datetime
import os
from pathlib import Path
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--log-dir", default="E:/Temp/opencode/shopmap-close-verification")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    log = Path(args.log_dir)
    log.mkdir(parents=True, exist_ok=True)
    if args.smoke:
        command = [sys.executable, str(root / "tests" / "smoke_close_windows.py")]
        label = "windows-smoke"
    else:
        label = "unit"
        command = [sys.executable, "-m", "unittest", "-v", "tests/test_close_lifecycle.py"]
    for path in (root / "shopmap").rglob("*.py"):
        ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    import_check = [sys.executable, "-c",
                    "import shopmap.app, shopmap.launcher, shopmap.publish_gui; "
                    "import shopmap.lifecycle, shopmap.process_state, shopmap.windows_tray, shopmap.owned_process; "
                    "print('targeted imports OK')"]
    commands = [command] if args.smoke else [import_check, command]
    exit_code = 0
    with (log / (label + ".log")).open("w", encoding="utf-8") as output:
        for cmd in commands:
            header = f"\nTIME {datetime.datetime.now().isoformat()}\nCWD {root}\nCOMMAND {subprocess.list2cmdline(cmd)}\n"
            output.write(header)
            output.flush()
            print(header, flush=True)
            result = subprocess.run(cmd, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    encoding="utf-8", errors="replace",
                                    env={**os.environ, "PYTHONIOENCODING": "utf-8"})
            output.write(result.stdout)
            output.write(f"\nEXIT CODE {result.returncode}\n")
            output.flush()
            print(result.stdout, end="")
            print(f"EXIT CODE {result.returncode}", flush=True)
            exit_code = exit_code or result.returncode
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
