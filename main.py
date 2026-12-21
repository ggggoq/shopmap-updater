"""程序入口（顶层脚本）。

为什么要有这一层：PyInstaller 冻结时会把入口脚本当成 `__main__` 执行，
此时它**不在任何包里**，所以 shopmap 内部用相对导入（from . import ...）会报
"attempted relative import with no known parent package"。
用顶层脚本 `from shopmap.launcher import main` 导入，shopmap 就以包的身份加载，相对导入正常。
"""
import sys
import threading


def _maybe_apply_update(argv: list[str]) -> int | None:
    if len(argv) >= 3 and argv[1] == "--apply-update":
        from shopmap.software_update import apply_update_cli
        return apply_update_cli(argv[2])
    return None


if __name__ == "__main__":
    _rc = _maybe_apply_update(sys.argv)
    if _rc is not None:
        sys.exit(_rc)

    from shopmap.launcher import main
    from shopmap import diag

    def report_thread_error(args):
        if not isinstance(args.exc_value, SystemExit):
            diag.report_hint("后台线程未处理异常", args.exc_value)
        threading.__excepthook__(args)

    threading.excepthook = report_thread_error
    sys.exit(main())
