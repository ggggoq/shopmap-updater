"""UI 模式开关：无头演练/自动化时不弹模态框。

为什么要这个：
tkinter 的 messagebox 是**模态**的 —— 它会卡住整个 Tk 事件循环。
后果有两个：
1. 无头演练时，一个错误框就是永久死等（实测踩过：② 导入出错 → 错误框 → 整个程序挂住）；
2. 真人使用时，一个错误框会把三个页签全锁住，只能点掉才能继续。

所以出错统一写进页签自己的日志区（那里本来就有完整上下文），
模态框只留给"必须人拍板"的确认类场景。
"""
from __future__ import annotations

_HEADLESS = False


def set_headless(v: bool = True) -> None:
    global _HEADLESS
    _HEADLESS = bool(v)


def is_headless() -> bool:
    return _HEADLESS


def _app_of(panel):
    return getattr(panel, "app", panel)


def _closing(panel):
    app = _app_of(panel)
    workers = getattr(app, "workers", None)
    return workers is not None and workers.stop.is_set()


def is_hidden(panel) -> bool:
    """判断主窗口是否处于隐藏到托盘（withdrawn）状态，避免模态弹窗卡死事件泵。"""
    app = _app_of(panel)
    if app is None:
        return False
    try:
        state_fn = getattr(app, "state", None)
        if callable(state_fn) and state_fn() == "withdrawn":
            return True
    except Exception:
        pass
    return bool(getattr(app, "hidden", False))


def _log_to(panel, title: str, text: str) -> None:
    try:
        panel.log.insert("end", f"❌ {title}：{text}\n")
        panel.log.see("end")
    except Exception:
        pass


def _defer_hidden(panel, title: str, text: str) -> None:
    _log_to(panel, title, text)
    try:
        from . import runlog
        runlog.record("隐藏态提示", f"{title}：{str(text).splitlines()[0][:200]}")
    except Exception:
        pass
    app = _app_of(panel)
    queue_fn = getattr(app, "queue_hidden_notice", None)
    if callable(queue_fn):
        try:
            queue_fn(title, text)
        except Exception:
            pass


def error(panel, title: str, text: str) -> None:
    """出错提示：headless/关闭中/隐藏态写日志不弹模态框，避免卡死 Tk 事件循环。"""
    if _HEADLESS or _closing(panel):
        _log_to(panel, title, text)
        return
    if is_hidden(panel):
        _defer_hidden(panel, title, text)
        return
    from tkinter import messagebox
    messagebox.showerror(title, text)


def info(panel, title: str, text: str) -> None:
    if _closing(panel):
        _log_to(panel, title, text)
        return
    if _HEADLESS:
        try:
            panel.log.insert("end", f"{title}：{text}\n")
        except Exception:
            pass
        return
    if is_hidden(panel):
        _defer_hidden(panel, title, text)
        return
    from tkinter import messagebox
    messagebox.showinfo(title, text)


def warn(panel, title: str, text: str) -> None:
    """提醒：headless/关闭中/隐藏态写日志，否则弹模态框。"""
    if _HEADLESS or _closing(panel):
        _log_to(panel, title, text)
        return
    if is_hidden(panel):
        _defer_hidden(panel, title, text)
        return
    from tkinter import messagebox
    messagebox.showwarning(title, text)


def confirm(panel, title: str, text: str) -> bool:
    """是/否确认：headless 直接返回 True（演练不阻塞），关闭中或隐藏态返回 False，否则弹 askyesno。"""
    if _closing(panel):
        return False
    if _HEADLESS:
        _log_to(panel, f"{title}（headless 自动确认）", text)
        return True
    if is_hidden(panel):
        _defer_hidden(panel, title, text)
        return False
    from tkinter import messagebox
    return bool(messagebox.askyesno(title, text))
