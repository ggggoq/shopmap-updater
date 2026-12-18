"""可控真实 Tk/Win32 冒烟；按用户授权与单元检查串行运行。

不创建 App、不调用 ensure_task、不读写钉钉、不启动浏览器。
跨进程复查用测试目录中的锁模拟，外部进程用只等待 stdin 的 Python 模拟。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shopmap.lifecycle import CloseController, Workers, checkpoint
from shopmap.process_state import GuiInstance, ProcessState
from shopmap import theme as T


def peer(mode, path):
    if mode == "--restore-peer":
        instance = GuiInstance(path)
        try:
            return int(instance.acquire_or_restore())
        finally:
            instance.close()
    lease = ProcessState(path).recheck_lease()
    if not lease.acquire():
        return 2
    try:
        print("READY", flush=True)
        sys.stdin.read()
    finally:
        lease.release()
    return 0


def main():
    if os.name != "nt":
        raise RuntimeError("本冒烟要求 Windows 交互桌面")
    errors, evidence = [], []
    with tempfile.TemporaryDirectory(prefix="shopmap-close-smoke-", dir="E:/Temp/opencode") as folder:
        instance = GuiInstance(folder)
        assert instance.acquire_or_restore()
        root = tk.Tk()
        root.title("关闭生命周期 · 隔离冒烟")
        root.geometry("640x360+60+60")
        root.workers = Workers()
        tk.Label(root, text="隔离冒烟：没有真实发布或计划任务操作").pack(pady=30)
        close = CloseController(root, instance, pause=instance.state.pause,
                                idle=instance.state.recheck_idle)
        if close.tray is None:
            root.destroy()
            instance.close()
            raise RuntimeError("真实托盘创建失败：" + close.tray_error)
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        external = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env, creationflags=0x08000000)
        active = subprocess.Popen(
            [sys.executable, __file__, "--recheck-peer", folder], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, creationflags=0x08000000)
        assert active.stdout.readline().strip() == b"READY"
        entered = [threading.Event() for _ in range(3)]
        finish = [threading.Event() for _ in range(3)]
        records = []

        def work():
            for row in range(3):
                checkpoint()
                entered[row].set()
                if not finish[row].wait(35):
                    raise RuntimeError("注入操作等待超时")
                records.append(row)  # 模拟提交后必须完整完成的结果记录
        worker = root.workers.start(work, name="可控长任务")
        deadline = time.monotonic() + 40

        def fail(exc):
            errors.append(f"{type(exc).__name__}: {exc}")
            for event in finish:
                event.set()
            root.destroy()

        def guarded(fn):
            def run():
                try:
                    fn()
                except BaseException as exc:
                    fail(exc)
            return run

        def until(predicate, then):
            def check():
                if time.monotonic() > deadline:
                    raise AssertionError("冒烟超时")
                if predicate():
                    then()
                else:
                    root.after(30, guarded(check))
            root.after(30, guarded(check))

        def hidden():
            def widgets(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from widgets(child)
            for scale in (1, 1.25, 1.5, 2):
                root.tk.call("tk", "scaling", 96 * scale / 72)
                close.ask_close()
                root.update()
                modal = close.dialog
                assert root.focus_get() is modal, ("focus", scale, root.focus_get())
                x, y = modal.body.winfo_rootx(), modal.body.winfo_rooty()
                right, bottom = x + modal.body.winfo_width(), y + modal.body.winfo_height()
                controls = [w for w in widgets(modal.body) if isinstance(w, (T.Btn, tk.Label))]
                assert len([w for w in controls if isinstance(w, T.Btn)]) == 3
                for control in controls:
                    assert control.winfo_ismapped(), (scale, control)
                    assert control.winfo_height() >= control.winfo_reqheight(), (scale, control)
                    assert control.winfo_rootx() >= x and control.winfo_rooty() >= y, (scale, control)
                    assert control.winfo_rootx() + control.winfo_width() <= right, (scale, control)
                    assert control.winfo_rooty() + control.winfo_height() <= bottom, (scale, control)
                close.choose("cancel")
            evidence.append("关闭弹窗在100/125/150/200%缩放下说明及三个按钮完整可见")

            # 键盘事件发给当前实际获焦控件；不向未获焦弹窗强行发送。
            close.ask_close()  # 真正创建主题 Modal
            root.update()
            modal = close.dialog
            assert root.focus_get() is modal
            root.focus_get().event_generate("<Escape>")
            assert not modal.winfo_exists() and not root.workers.stop.is_set()

            close.ask_close()
            root.update()
            modal = close.dialog
            x_button = next(w for w in widgets(modal.body)
                            if isinstance(w, tk.Label) and w.cget("text") == "✕")
            x_button.event_generate("<Button-1>", x=4, y=4)
            assert not modal.winfo_exists() and not root.workers.stop.is_set()

            close.ask_close()
            close.choose("cancel")
            assert not root.workers.stop.is_set()
            evidence.append("实际获焦的Escape、弹窗×及取消按钮均无副作用")
            close.ask_close()
            root.update()
            assert root.focus_get() is close.dialog
            root.focus_get().event_generate("<Return>")  # 默认操作是后台继续
            assert root.state() == "withdrawn"
            finish[0].set()
            until(lambda: entered[1].is_set(), restore_from_tray)

        def restore_from_tray():
            assert records == [0] and root.state() == "withdrawn"
            evidence.append("隐藏后当前任务完成且本批下一条继续")
            post = close.tray.user.PostMessageW
            post.restype = wintypes.BOOL
            post.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
            assert post(close.tray.hwnd, close.tray.MESSAGE, 0, (1 << 16) | 0x202)
            until(lambda: root.state() != "withdrawn", duplicate_open)

        def duplicate_open():
            evidence.append("真实 Win32 托盘消息恢复同一 Tk 窗口")
            close.hide()
            result = subprocess.run([sys.executable, __file__, "--restore-peer", folder],
                                    env=env, capture_output=True, timeout=5, creationflags=0x08000000)
            assert result.returncode == 0, result.stderr
            until(lambda: root.state() != "withdrawn", begin_exit)

        def begin_exit():
            evidence.append("第二进程未创建新实例，原窗口恢复且任务未重复")
            close.request_exit()
            assert root.workers.stop.is_set()
            assert "正在退出" in root.title()
            finish[1].set()
            until(lambda: not worker.is_alive() and close.paused, release_external_recheck)

        def release_external_recheck():
            assert records == [0, 1] and not entered[2].is_set()
            assert root.winfo_exists() and close.dialog.winfo_exists()
            assert not instance.state.recheck_idle()
            assert external.poll() is None
            evidence.append("退出保留当前结果、未启动下一条，等待活跃复查且不干预外部进程")
            active.stdin.close()
            assert active.wait(timeout=3) == 0
            # controller 在自己的下一次 tick 完成退出。

        root.report_callback_exception = lambda _t, exc, _tb: fail(exc)
        until(lambda: entered[0].is_set(), hidden)
        root.after(41000, guarded(lambda: (_ for _ in ()).throw(AssertionError("冒烟总超时"))))
        try:
            root.mainloop()
            assert not errors, errors
            assert records == [0, 1]
            assert close._closed
            assert external.poll() is None
            evidence.append("复查收尾后主循环结束，所有本工具工作线程已结束")
        finally:
            for event in finish:
                event.set()
            worker.join(3)
            close.dispose()
            instance.close()
            for process in (active, external):
                if not process.stdin.closed:
                    process.stdin.close()
                process.wait(timeout=3)
                if process.stdout is not None:
                    process.stdout.close()
                process.stderr.close()
            try:
                root.destroy()
            except tk.TclError:
                pass

        # 独立验证创建托盘失败；仍保留可从任务栏操作的窗口。
        root = tk.Tk()
        root.workers = Workers()
        root.geometry("400x160+80+80")
        def unavailable(*_args):
            raise OSError("注入托盘失败")
        fallback = CloseController(root, instance, pause=lambda: None, idle=lambda: True,
                                   tray_factory=unavailable)
        try:
            root.update()
            with patch("tkinter.messagebox.showwarning") as warning:
                assert not fallback.hide()
                warning.assert_called_once()
            assert root.state() != "withdrawn"
            evidence.append("托盘创建失败保持窗口可恢复")
        finally:
            fallback.dispose()
            root.destroy()
        for line in evidence:
            print("PASS " + line)
        print("PASS 所有操作都在隔离测试目录，计划任务、钉钉、浏览器均未调用")
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] in ("--restore-peer", "--recheck-peer"):
        raise SystemExit(peer(sys.argv[1], sys.argv[2]))
    raise SystemExit(main())
