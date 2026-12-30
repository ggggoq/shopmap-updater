"""Phase 1 启动稳定性、托盘线程隔离、入口诊断、配置容错与 Oracle P1/P2 回归专项单测（全静默无弹窗）。"""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import faulthandler
import gc
import json
import os
from pathlib import Path
import queue
import re
import sys
import tempfile
import threading
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import weakref

import main as app_main
from shopmap import datepicker
from shopmap import diag
from shopmap import gui as map_gui
from shopmap import importer_gui
from shopmap import launcher
from shopmap import lifecycle
from shopmap import owned_process
from shopmap import process_state
from shopmap import publish_gui
from shopmap import review_gui
from shopmap import runlog
from shopmap import settings
from shopmap import software_update
from shopmap import theme as T
from shopmap import ui_mode
from shopmap import update_notice
from shopmap.lifecycle import CloseController, Workers, checkpoint, stop_current_work, stopping
from shopmap.process_state import FileLease, GuiInstance
from shopmap.publish import login as pub_login
from shopmap.update_notice import UpdateNotice
from shopmap.windows_tray import WindowsTray


def _temp_dir():
    base = Path("E:/Temp/opencode")
    return tempfile.TemporaryDirectory(prefix="shopmap-startup-test-", dir=base if base.is_dir() else None)


class _SilentRoot:
    """全静默模拟 Tk 根窗口，不创建任何系统窗口。"""
    def __init__(self):
        self.workers = Workers()
        self.hidden = False
        self.destroyed = False
        self.scheduled: list[tuple[int, object]] = []
        self.attrs: list[tuple[str, object]] = []
        self._state = "normal"
        self.lifted = 0
        self.focused = 0
        self.notices: list[tuple[str, str]] = []
        self.flushed = 0

    def protocol(self, *_args):
        pass

    def after(self, delay, action):
        token = f"job-{len(self.scheduled) + 1}"
        self.scheduled.append((delay, action))
        return token

    def after_cancel(self, _token):
        pass

    def withdraw(self):
        self.hidden = True
        self._state = "withdrawn"

    def deiconify(self):
        self.hidden = False
        if self._state == "withdrawn":
            self._state = "normal"

    def state(self, new_state=None):
        if new_state is not None:
            self._state = new_state
        return self._state

    def attributes(self, name, value):
        self.attrs.append((name, value))

    def lift(self):
        self.lifted += 1

    def focus_force(self):
        self.focused += 1

    def title(self, text):
        self.heading = text

    def destroy(self):
        self.destroyed = True

    def winfo_id(self):
        return 0x12340

    def queue_hidden_notice(self, title, text):
        self.notices.append((title, text))

    def flush_hidden_notices(self):
        self.flushed += 1
        self.notices.clear()


class TestSingleInstanceAndWakeup(unittest.TestCase):
    def setUp(self):
        self._sandbox = Path(self.enterContext(_temp_dir()))
        self.enterContext(patch.object(runlog, "log_dir", return_value=self._sandbox / "runlogs"))
        self.enterContext(patch.object(runlog, "_SESSION_FILE", None))
        self.enterContext(patch.object(diag, "log_dir", return_value=self._sandbox / "diaglogs"))
        self.enterContext(patch.object(diag, "_desktop_folder", return_value=self._sandbox / "fake_desktop"))

    def test_file_lease_retries_transient_permission_error_and_succeeds(self):
        with _temp_dir() as folder:
            lock_path = Path(folder) / "gui.lock"
            lease = FileLease(lock_path)
            orig_open = Path.open
            calls = {"n": 0}

            def flaky_open(path_obj, *args, **kwargs):
                if path_obj == lock_path:
                    calls["n"] += 1
                    if calls["n"] <= 2:
                        raise PermissionError(13, "360 transient scan lock")
                return orig_open(path_obj, *args, **kwargs)

            with patch.object(Path, "open", flaky_open):
                self.assertTrue(lease.acquire(retries=3, retry_delay=0.005))
            try:
                self.assertEqual(calls["n"], 3)
            finally:
                lease.release()

    def test_file_lease_distinguishes_permanent_permission_denied_from_busy(self):
        with _temp_dir() as folder:
            lease = FileLease(Path(folder) / "gui.lock")
            with patch.object(Path, "open", side_effect=PermissionError(13, "acl denied")):
                self.assertFalse(lease.acquire(retries=2, retry_delay=0.005))
            self.assertEqual(lease.last_error, "permission_denied")

            # launcher.main() 遇 permission_denied 返回 1 且不误报“后台已有实例运行”
            fake_local = Path(folder) / "localapp"
            fake_inst = GuiInstance(folder)
            orig_open = Path.open

            def deny_lock_open(path_obj, *args, **kwargs):
                if Path(path_obj).name == "gui.lock":
                    raise PermissionError(13, "acl denied")
                return orig_open(path_obj, *args, **kwargs)

            with patch.dict(os.environ, {"LOCALAPPDATA": str(fake_local)}), \
                 patch.object(settings, "work_dir", return_value=Path(folder) / "data"), \
                 patch.object(process_state, "GuiInstance", return_value=fake_inst), \
                 patch.object(Path, "open", deny_lock_open), \
                 patch.object(launcher, "_show_win32_messagebox", return_value=True) as msgbox:
                rc = launcher.main(["一键分发工具.exe"])
            self.assertEqual(rc, 1)
            msgbox.assert_called_once()
            title, body, _flags = msgbox.call_args.args
            self.assertIn("无法访问", title)
            self.assertNotIn("已在后台运行", body)
            boot = (fake_local / "ShopMap" / "logs" / "bootstrap.log").read_text(encoding="utf-8")
            self.assertIn("stage=lock_permission_denied", boot)

    def test_corrupt_non_ascii_protocol_files_self_heal_and_init_error_releases_lock(self):
        with _temp_dir() as folder:
            root = Path(folder)
            # 预先写入非法非 ASCII 字节，模拟历史损坏协议文件
            (root / "restore.request").write_bytes(b"\xff\xfe\x80\x81bad")
            (root / "restore.ack").write_bytes(b"\xff\xfe\x80\x81bad")
            (root / "gui.owner.json").write_bytes(b"\xff\xfe\x80\x81bad")

            first = GuiInstance(root)
            self.assertTrue(first.acquire_or_restore())
            try:
                # 损坏文件不会阻断持锁，且合法的双向握手正常完成（含连续三开多 token ACK 环）
                tok_b = first.request_restore()
                self.assertEqual(first.peek_restore(), tok_b)
                first.mark_restore_handled(tok_b)
                self.assertTrue(first.ack_restore(tok_b))
                tok_c = first.request_restore()
                self.assertEqual(first.peek_restore(), tok_c)
                first.mark_restore_handled(tok_c)
                self.assertTrue(first.ack_restore(tok_c))
                # 两个 token 均保留在 ACK 环内，连续三开不会互相覆盖导致前一个误超时
                self.assertTrue(first._has_ack(tok_b))
                self.assertTrue(first._has_ack(tok_c))
            finally:
                first.close()

            # _on_acquired 内部异常必须立即回滚 owner 并释放字节锁
            broken = GuiInstance(root)
            with patch.object(broken, "write_owner", side_effect=RuntimeError("boom-on-acquired")):
                with self.assertRaisesRegex(RuntimeError, "boom-on-acquired"):
                    broken.acquire_or_restore()
            self.assertFalse(broken.owner_path.exists())
            self.assertIsNone(broken.lease.file)
            # 下一实例必须能立刻成功拿锁
            next_inst = GuiInstance(root)
            try:
                self.assertTrue(next_inst.acquire_or_restore())
            finally:
                next_inst.close()

    def test_owner_json_write_update_read_and_safe_cleanup(self):
        with _temp_dir() as folder:
            first, second = GuiInstance(folder), GuiInstance(folder)
            self.assertTrue(first.acquire_or_restore())
            try:
                owner = second.read_owner()
                self.assertIsInstance(owner, dict)
                self.assertEqual(owner["pid"], os.getpid())
                self.assertEqual(owner["hwnd"], 0)
                self.assertEqual(owner["exe"], sys.executable)
                self.assertGreater(owner["started_at"], 0)

                first.update_hwnd(98765)
                updated = second.read_owner()
                self.assertEqual(updated["hwnd"], 98765)

                # 第二实例未持锁时 close() 绝不能误删第一实例的 gui.owner.json
                second.close()
                self.assertTrue(first.owner_path.is_file())
            finally:
                first.close()
            self.assertFalse(first.owner_path.exists())

    def test_two_way_restore_handshake_with_foreground_unlock_and_strong_restore(self):
        with _temp_dir() as folder:
            first, second = GuiInstance(folder), GuiInstance(folder)
            self.assertTrue(first.acquire_or_restore())
            fake_owner_pid = os.getpid() + 77777
            first.owner_path.write_text(
                json.dumps({"pid": fake_owner_pid, "hwnd": 0x12340, "exe": sys.executable, "started_at": time.time()}),
                encoding="utf-8",
            )
            root = _SilentRoot()
            root._state = "iconic"
            tray = Mock()
            win32_calls: list[tuple[int, bool]] = []
            allow_calls: list[int] = []
            ctrl = CloseController(
                root, first, pause=lambda: None, idle=lambda: True, tray_factory=lambda *_: tray
            )
            self.addCleanup(ctrl.dispose)

            stop_pump = threading.Event()

            def simulate_first_tick():
                while not stop_pump.is_set():
                    with patch.object(lifecycle, "_win32_bring_to_front",
                                      side_effect=lambda hwnd, keep_zoomed=False: win32_calls.append((hwnd, keep_zoomed))):
                        ctrl._tick()
                    if not root.hidden and root.lifted > 0:
                        return
                    time.sleep(0.02)

            pumper = threading.Thread(target=simulate_first_tick, daemon=True)
            pumper.start()
            try:
                with patch.object(process_state, "_pid_alive", return_value=True), \
                     patch.object(process_state, "_allow_set_foreground",
                                  side_effect=lambda pid: (allow_calls.append(pid), True)[1]):
                    acquired = second.acquire_or_restore(ack_timeout=1.5, ack_poll=0.02)
                self.assertFalse(acquired)
                self.assertEqual(second.restore_status, "restored")
                self.assertEqual(allow_calls, [fake_owner_pid])
            finally:
                stop_pump.set()
                pumper.join(2)
                first.close()
                second.close()

            self.assertEqual(root.state(), "normal")
            self.assertTrue(any(k == "-topmost" and v is True for k, v in root.attrs))
            topmost_jobs = [fn for delay, fn in root.scheduled if delay == 120]
            self.assertTrue(topmost_jobs)
            topmost_jobs[-1]()
            self.assertEqual(root.attrs[-1], ("-topmost", False))
            if os.name == "nt":
                self.assertTrue(win32_calls)

    def test_dead_old_owner_allows_reacquire_and_normal_startup(self):
        with _temp_dir() as folder:
            first, second = GuiInstance(folder), GuiInstance(folder)
            self.assertTrue(first.acquire_or_restore())
            fake_dead_pid = os.getpid() + 88888
            first.owner_path.write_text(
                json.dumps({"pid": fake_dead_pid, "hwnd": 0, "exe": sys.executable, "started_at": time.time()}),
                encoding="utf-8",
            )
            alive = {"v": True}

            def release_after_request():
                deadline = time.monotonic() + 2.0
                while not first.peek_restore_tokens() and not first.request.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                first.lease.release()
                alive["v"] = False

            t = threading.Thread(target=release_after_request, daemon=True)
            t.start()
            try:
                with patch.object(process_state, "_pid_alive", side_effect=lambda _pid: alive["v"]), \
                     patch.object(process_state, "_allow_set_foreground", return_value=True):
                    acquired = second.acquire_or_restore(ack_timeout=1.2, ack_poll=0.02)
                self.assertTrue(acquired)
                self.assertEqual(second.restore_status, "reacquired")
                owner = second.read_owner()
                self.assertEqual(owner["pid"], os.getpid())
            finally:
                t.join(2)
                second.close()
                first.close()

    def test_timeout_alert_branch_logs_bootstrap_and_notifies_without_silent_exit(self):
        with _temp_dir() as folder:
            fake_local = Path(folder) / "localapp"
            fake_instance = SimpleNamespace(
                acquire_or_restore=Mock(return_value=False),
                restore_status="timeout",
                owner_info={"pid": 43210},
                close=Mock(),
            )
            with patch.dict(os.environ, {"LOCALAPPDATA": str(fake_local)}), \
                 patch.object(settings, "work_dir", return_value=Path(folder) / "data"), \
                 patch.object(process_state, "GuiInstance", return_value=fake_instance), \
                 patch.object(launcher, "_show_win32_messagebox", return_value=True) as msgbox:
                rc = launcher.main(["一键分发工具.exe"])
            self.assertEqual(rc, 0)
            msgbox.assert_called_once()
            title, body, _flags = msgbox.call_args.args
            self.assertIn("后台运行", title)
            self.assertIn("43210", body)
            self.assertIn("托盘", body)
            boot_log = (fake_local / "ShopMap" / "logs" / "bootstrap.log").read_text(encoding="utf-8")
            self.assertIn("stage=lock_busy_timeout", boot_log)
            self.assertIn("owner_pid=43210", boot_log)

    def test_consume_restore_transient_permission_error_never_destroys_tray(self):
        root = _SilentRoot()
        tray = Mock()
        instance = SimpleNamespace(
            consume_restore=Mock(side_effect=PermissionError(13, "transient")),
            ack_restore=Mock(),
        )
        ctrl = CloseController(
            root, instance, pause=lambda: None, idle=lambda: True, tray_factory=lambda *_: tray
        )
        self.addCleanup(ctrl.dispose)
        ctrl._tick()
        self.assertIs(ctrl.tray, tray)
        tray.close.assert_not_called()
        tray.poll.assert_called_once()

    def test_lifecycle_tick_survives_restore_tclerror_and_acks_on_retry(self):
        with _temp_dir() as folder:
            first = GuiInstance(folder)
            self.assertTrue(first.acquire_or_restore())
            try:
                root = _SilentRoot()
                root.withdraw()
                deiconify_calls = {"n": 0}
                orig_deiconify = root.deiconify

                def flaky_deiconify():
                    deiconify_calls["n"] += 1
                    if deiconify_calls["n"] == 1:
                        raise tk.TclError("injected first-round restore failure")
                    return orig_deiconify()

                root.deiconify = flaky_deiconify
                tray = Mock()
                ctrl = CloseController(
                    root, first, pause=lambda: None, idle=lambda: True, tray_factory=lambda *_: tray
                )
                self.addCleanup(ctrl.dispose)
                sched_before = len(root.scheduled)

                tok = first.request_restore()
                # 第一轮：restore 抛 TclError，但 _tick 绝不可断泵，不推进 _last，不写 ACK
                ctrl._tick()
                self.assertEqual(deiconify_calls["n"], 1)
                self.assertGreater(len(root.scheduled), sched_before)
                self.assertFalse(first._has_ack(tok))
                self.assertEqual(first.peek_restore(), tok)

                # 第二轮：同一 token 重试恢复成功，推进 _last 并写回匹配 ACK
                sched_mid = len(root.scheduled)
                ctrl._tick()
                self.assertEqual(deiconify_calls["n"], 2)
                self.assertGreater(len(root.scheduled), sched_mid)
                self.assertFalse(root.hidden)
                self.assertTrue(first._has_ack(tok))
                self.assertEqual(first.peek_restore(), "")
            finally:
                first.close()

    def test_hide_refuses_to_hide_when_tray_alive_is_false(self):
        root = _SilentRoot()
        dead_tray = Mock()
        dead_tray.alive = False
        ctrl = CloseController(
            root,
            SimpleNamespace(consume_restore=lambda: False),
            pause=lambda: None,
            idle=lambda: True,
            tray_factory=lambda *_: dead_tray,
        )
        self.addCleanup(ctrl.dispose)
        with patch("tkinter.messagebox.showwarning") as warn:
            self.assertFalse(ctrl.hide())
        warn.assert_called_once()
        self.assertFalse(root.hidden)
        self.assertIsNone(ctrl.tray)

    def test_hidden_window_never_blocks_with_modal_messagebox(self):
        root = _SilentRoot()
        root.withdraw()
        panel = SimpleNamespace(app=root, log=SimpleNamespace(insert=Mock(), see=Mock()))
        with patch("tkinter.messagebox.showerror") as m_err, \
             patch("tkinter.messagebox.showwarning") as m_warn, \
             patch("tkinter.messagebox.showinfo") as m_info, \
             patch("tkinter.messagebox.askyesno") as m_ask:
            ui_mode.error(panel, "出错", "隐藏态不阻塞")
            ui_mode.warn(panel, "提醒", "隐藏态不阻塞")
            ui_mode.info(panel, "提示", "隐藏态不阻塞")
            ans = ui_mode.confirm(panel, "确认", "隐藏态不阻塞")
        self.assertFalse(ans)
        m_err.assert_not_called()
        m_warn.assert_not_called()
        m_info.assert_not_called()
        m_ask.assert_not_called()
        self.assertEqual(len(root.notices), 4)


class _FakeWin32Env:
    """可控模拟 Win32 消息循环（运行在真实后台托盘线程中），零桌面弹窗/图标副作用。"""
    def __init__(self, *, taskbar_msg: int = 0xC123, menu_choice: int = 0, block_add_event: threading.Event | None = None):
        self.taskbar_msg = taskbar_msg
        self.menu_choice = menu_choice
        self.block_add_event = block_add_event
        self.add_entered = threading.Event()
        self._q_lock = threading.Lock()
        self._thread_qs: "dict[int, queue.Queue[tuple[int, int, int, int] | None]]" = {}
        self._hwnd_owner: dict[int, int] = {}
        self._hwnd_wndproc: dict[int, object] = {}
        self.wndproc = None
        self.hwnd_counter = 0x5000
        self.active_hwnds: set[int] = set()
        self.active_atoms: dict[int, str] = {}
        self.registered_classes: list[str] = []
        self.shell_calls: list[tuple[int, int]] = []  # (cmd, thread_ident)
        self.menu_trace: list[str] = []
        self.post_calls: list[tuple[int, int, int, int]] = []
        self.call_order: list[str] = []
        self.user = self._build_user()
        self.shell = self._build_shell()
        self.kernel = self._build_kernel()

    @staticmethod
    def _cur_tid() -> int:
        return threading.get_ident() & 0xFFFFFFFF

    def _queue_for(self, tid: int) -> "queue.Queue[tuple[int, int, int, int] | None]":
        key = int(tid)
        with self._q_lock:
            q = self._thread_qs.get(key)
            if q is None:
                q = queue.Queue()
                self._thread_qs[key] = q
            return q

    def _build_kernel(self):
        dll = SimpleNamespace()
        dll.GetModuleHandleW = Mock(return_value=0x1000)
        dll.GetCurrentThreadId = Mock(side_effect=self._cur_tid)
        return dll

    def _build_shell(self):
        dll = SimpleNamespace()

        def notify(cmd, _ptr):
            c = int(cmd)
            self.shell_calls.append((c, threading.get_ident()))
            if c == WindowsTray.NIM_ADD:
                self.call_order.append("NIM_ADD")
                self.add_entered.set()
                if self.block_add_event is not None:
                    self.block_add_event.wait(timeout=5.0)
            elif c == WindowsTray.NIM_DELETE:
                self.call_order.append("NIM_DELETE")
            return 1

        dll.Shell_NotifyIconW = Mock(side_effect=notify)
        return dll

    def _build_user(self):
        dll = SimpleNamespace()

        def register_class(cls_ptr):
            self.wndproc = cls_ptr._obj.proc
            cname = str(cls_ptr._obj.name)
            self.registered_classes.append(cname)
            atom = len(self.registered_classes) + 100
            self.active_atoms[atom] = cname
            return atom

        def unregister_class(name, _inst):
            for k, v in list(self.active_atoms.items()):
                if v == str(name):
                    del self.active_atoms[k]
                    return 1
            return 0

        def create_window(*_args):
            self.hwnd_counter += 1
            hwnd = self.hwnd_counter
            tid = self._cur_tid()
            self.active_hwnds.add(hwnd)
            self._hwnd_owner[hwnd] = tid
            self._hwnd_wndproc[hwnd] = self.wndproc
            self._queue_for(tid)
            return hwnd

        def destroy_window(hwnd):
            h = int(hwnd)
            self.active_hwnds.discard(h)
            proc = self._hwnd_wndproc.get(h) or self.wndproc
            if proc is not None:
                proc(h, WindowsTray.WM_DESTROY, 0, 0)
            self._hwnd_owner.pop(h, None)
            self._hwnd_wndproc.pop(h, None)
            return 1

        def get_message(msg_ptr, _hwnd, _fmin, _fmax):
            item = self._queue_for(self._cur_tid()).get()
            if item is None:
                return 0
            hwnd, msg, wp, lp = item
            msg_ptr._obj.hWnd = hwnd
            msg_ptr._obj.message = msg
            msg_ptr._obj.wParam = wp
            msg_ptr._obj.lParam = lp
            return 1

        def dispatch_message(msg_ptr):
            m = msg_ptr._obj
            proc = self._hwnd_wndproc.get(int(m.hWnd)) or self.wndproc
            if proc is not None:
                return proc(m.hWnd, m.message, m.wParam, m.lParam)
            return 0

        def post_message(hwnd, msg, wp, lp):
            h = int(hwnd or 0)
            self.post_calls.append((h, int(msg), int(wp), int(lp)))
            if int(msg) == WindowsTray.WM_CLOSE:
                self.call_order.append("POST_WM_CLOSE")
            if int(msg) == WindowsTray.WM_NULL:
                self.menu_trace.append("PostMessageW(WM_NULL)")
            tid = self._hwnd_owner.get(h)
            if tid is None:
                return 0
            self._queue_for(tid).put((h, int(msg), int(wp), int(lp)))
            return 1

        def post_thread_message(tid, msg, _wp, _lp):
            if int(msg) == WindowsTray.WM_QUIT:
                self._queue_for(int(tid)).put(None)
            return 1

        def post_quit(_code):
            self._queue_for(self._cur_tid()).put(None)

        def set_foreground(_hwnd):
            self.menu_trace.append("SetForegroundWindow")
            return 1

        def track_popup(*_args):
            self.menu_trace.append("TrackPopupMenu")
            return self.menu_choice

        def destroy_menu(_hmenu):
            self.menu_trace.append("DestroyMenu")
            return 1

        dll.RegisterClassW = Mock(side_effect=register_class)
        dll.UnregisterClassW = Mock(side_effect=unregister_class)
        dll.CreateWindowExW = Mock(side_effect=create_window)
        dll.DefWindowProcW = Mock(return_value=0)
        dll.DestroyWindow = Mock(side_effect=destroy_window)
        dll.RegisterWindowMessageW = Mock(return_value=self.taskbar_msg)
        dll.LoadIconW = Mock(return_value=0x2222)
        dll.LoadImageW = Mock(return_value=0)
        dll.DestroyIcon = Mock(return_value=1)
        dll.GetMessageW = Mock(side_effect=get_message)
        dll.TranslateMessage = Mock(return_value=1)
        dll.DispatchMessageW = Mock(side_effect=dispatch_message)
        dll.PostMessageW = Mock(side_effect=post_message)
        dll.PostThreadMessageW = Mock(side_effect=post_thread_message)
        dll.PostQuitMessage = Mock(side_effect=post_quit)
        dll.SetForegroundWindow = Mock(side_effect=set_foreground)
        dll.CreatePopupMenu = Mock(return_value=0x9999)
        dll.AppendMenuW = Mock(return_value=1)
        dll.TrackPopupMenu = Mock(side_effect=track_popup)
        dll.DestroyMenu = Mock(side_effect=destroy_menu)
        dll.GetCursorPos = Mock(return_value=1)
        return dll

    def windll_factory(self, name, **_kwargs):
        return {"user32": self.user, "shell32": self.shell, "kernel32": self.kernel}[name]


@unittest.skipUnless(os.name == "nt", "WindowsTray 仅在 Windows 运行")
class TestWindowsTrayIsolation(unittest.TestCase):
    def test_start_stop_10_cycles_no_thread_or_handle_leak_and_exclusive_tray_thread_cleanup(self):
        main_tid = threading.main_thread().ident
        before_threads = {t.ident for t in threading.enumerate() if t.name.startswith("ShopMapTray-")}
        for _ in range(10):
            env = _FakeWin32Env()
            with patch.object(ctypes, "WinDLL", side_effect=env.windll_factory), \
                 patch.object(T, "icon_path", return_value=None):
                tray = WindowsTray(lambda: None, lambda: None)
                self.assertTrue(tray.alive)
                self.assertIsNotNone(tray._thread)
                self.assertTrue(tray._thread.daemon)
                tray_tid = tray._thread.ident
                self.assertNotEqual(tray_tid, main_tid)
                tray.close()
                self.assertFalse(tray.alive)
                self.assertEqual(env.active_hwnds, set())
                self.assertEqual(env.active_atoms, {})
                # 所有 Shell_NotifyIconW（增/设版本/删）均严格归托盘后台线程独占，主线程绝不直接调用
                self.assertTrue(env.shell_calls)
                for _cmd, caller_tid in env.shell_calls:
                    self.assertEqual(caller_tid, tray_tid)
                cmds = [cmd for cmd, _tid in env.shell_calls]
                self.assertIn(WindowsTray.NIM_ADD, cmds)
                self.assertIn(WindowsTray.NIM_DELETE, cmds)
                # 主线程发 POST_WM_CLOSE 后由后台线程完成 NIM_DELETE 并退出
                self.assertIn("POST_WM_CLOSE", env.call_order)
                self.assertLess(env.call_order.index("POST_WM_CLOSE"), env.call_order.index("NIM_DELETE"))
        after_threads = {t.ident for t in threading.enumerate() if t.name.startswith("ShopMapTray-")}
        self.assertEqual(after_threads, before_threads)

    def test_tray_init_timeout_close_never_deadlocks_main_thread_and_same_object_restarts(self):
        # 1) 模拟 Explorer 卡死导致 Shell_NotifyIconW(NIM_ADD) 阻塞，主线程超时关闭必须在 < 2.5s 返回绝不死锁
        unblock = threading.Event()
        env = _FakeWin32Env(block_add_event=unblock)
        main_tid = threading.main_thread().ident
        tray = None
        try:
            with patch.object(ctypes, "WinDLL", side_effect=env.windll_factory), \
                 patch.object(T, "icon_path", return_value=None):
                tray = WindowsTray(lambda: None, lambda: None, auto_start=False)
                t0 = time.monotonic()
                with self.assertRaisesRegex(OSError, "超时"):
                    tray.start(timeout=0.1)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 2.5, f"主线程 close() 发生无界阻塞，耗时 {elapsed:.2f}s")
                self.assertFalse(tray.alive)
                # 解除后台阻塞，确认迟到的托盘线程自动执行 NIM_DELETE 并彻底清理退出
                bg_thread = tray._thread
                unblock.set()
                if bg_thread is not None:
                    bg_thread.join(timeout=2.0)
                    self.assertFalse(bg_thread.is_alive())
                self.assertEqual(env.active_hwnds, set())
                self.assertEqual(env.active_atoms, {})
                self.assertTrue(all(tid != main_tid for _cmd, tid in env.shell_calls))
                self.assertIn(WindowsTray.NIM_DELETE, [cmd for cmd, _tid in env.shell_calls])
        finally:
            unblock.set()

        # 2) 同一个 WindowsTray 对象重复 start()/close() 使用独立类名且零残留
        env2 = _FakeWin32Env()
        with patch.object(ctypes, "WinDLL", side_effect=env2.windll_factory), \
             patch.object(T, "icon_path", return_value=None):
            t = WindowsTray(lambda: None, lambda: None, auto_start=False)
            t.start()
            cls1 = t.class_name
            self.assertTrue(t.alive)
            t.close()
            self.assertFalse(t.alive)
            t.start()
            cls2 = t.class_name
            self.assertNotEqual(cls1, cls2)
            self.assertTrue(t.alive)
            t.close()
            self.assertFalse(t.alive)
            self.assertEqual(env2.active_hwnds, set())
            self.assertEqual(env2.active_atoms, {})

    def test_double_click_and_context_menu_dispatch_on_main_thread_only(self):
        env = _FakeWin32Env(menu_choice=WindowsTray.CMD_QUIT)
        callback_threads: list[tuple[str, int]] = []
        with patch.object(ctypes, "WinDLL", side_effect=env.windll_factory), \
             patch.object(T, "icon_path", return_value=None):
            tray = WindowsTray(
                lambda: callback_threads.append(("restore", threading.get_ident())),
                lambda: callback_threads.append(("quit", threading.get_ident())),
            )
            try:
                env.user.PostMessageW(tray.hwnd, tray.MESSAGE, 0, WindowsTray.WM_LBUTTONDBLCLK)
                env.user.PostMessageW(tray.hwnd, tray.MESSAGE, 0, WindowsTray.WM_RBUTTONUP)
                deadline = time.monotonic() + 2.0
                while tray.events.qsize() < 2 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(callback_threads, [])
                self.assertEqual(
                    env.menu_trace,
                    ["SetForegroundWindow", "TrackPopupMenu", "PostMessageW(WM_NULL)", "DestroyMenu"],
                )
                tray.poll()
                self.assertEqual(
                    callback_threads,
                    [
                        ("restore", threading.main_thread().ident),
                        ("quit", threading.main_thread().ident),
                    ],
                )
            finally:
                tray.close()

    def test_taskbar_created_zero_never_triggers_recreate_on_wm_null(self):
        env = _FakeWin32Env(taskbar_msg=0)
        with patch.object(ctypes, "WinDLL", side_effect=env.windll_factory), \
             patch.object(T, "icon_path", return_value=None):
            tray = WindowsTray(lambda: None, lambda: None)
            try:
                add_before = sum(1 for cmd, _tid in env.shell_calls if cmd == WindowsTray.NIM_ADD)
                env.user.PostMessageW(tray.hwnd, WindowsTray.WM_NULL, 0, 0)
                time.sleep(0.08)
                add_after = sum(1 for cmd, _tid in env.shell_calls if cmd == WindowsTray.NIM_ADD)
                self.assertEqual(add_before, 1)
                self.assertEqual(add_after, 1)
            finally:
                tray.close()


class TestEntryAndBootstrapDiagnostics(unittest.TestCase):
    def setUp(self):
        self._sandbox = Path(self.enterContext(_temp_dir()))
        self.enterContext(patch.object(runlog, "log_dir", return_value=self._sandbox / "runlogs"))
        self.enterContext(patch.object(runlog, "_SESSION_FILE", None))
        self.enterContext(patch.object(diag, "log_dir", return_value=self._sandbox / "diaglogs"))
        self.enterContext(patch.object(diag, "_desktop_folder", return_value=self._sandbox / "fake_desktop"))

    def test_ensure_stdio_replaces_only_none_streams(self):
        orig_out, orig_err = sys.stdout, sys.stderr
        try:
            sys.stdout = None
            app_main._ensure_stdio()
            self.assertIsNotNone(sys.stdout)
            self.assertIs(sys.stderr, orig_err)
            sys.stdout.write("safe-devnull\n")
            sys.stdout.flush()
        finally:
            sys.stdout, sys.stderr = orig_out, orig_err

    def test_faulthandler_and_bootstrap_log_with_multibyte_no_newline_utf8_truncation(self):
        with _temp_dir() as folder:
            fake_local = Path(folder) / "localapp"
            with patch.dict(os.environ, {"LOCALAPPDATA": str(fake_local)}):
                fh_path = app_main._enable_faulthandler()
                self.assertIsNotNone(fh_path)
                self.assertTrue(fh_path.is_file())
                self.assertTrue(faulthandler.is_enabled())
                self.assertIsNotNone(app_main._FAULT_LOG_FH)

                # 写入 > 600KB 无换行纯多字节中文，验证按 UTF-8 安全边界截断后严格解码 0 错误
                boot = fake_local / "ShopMap" / "logs" / "bootstrap.log"
                boot.parent.mkdir(parents=True, exist_ok=True)
                payload = "中文启动里程碑无换行测试" * 18000  # ~648KB UTF-8, 0 newlines
                boot.write_text(payload, encoding="utf-8")
                self.assertGreater(boot.stat().st_size, 600 * 1024)

                written = launcher.bootstrap_log("app_ready", mode="gui", detail="hwnd=123")
                self.assertEqual(written, boot)
                # 严格 UTF-8 解码，不能有任何非法截断字节
                content = boot.read_text(encoding="utf-8")
                self.assertIn("stage=app_ready hwnd=123", content)
                self.assertLess(boot.stat().st_size, launcher.BOOTSTRAP_MAX_BYTES)

            try:
                faulthandler.disable()
            except Exception:
                pass
            if app_main._FAULT_LOG_FH is not None:
                app_main._FAULT_LOG_FH.close()
                app_main._FAULT_LOG_FH = None

    def test_cli_headless_flags_and_fatal_never_invoke_messagebox_strictly(self):
        with _temp_dir() as folder:
            ws_logs = Path(folder) / "ws_logs"
            local_app = Path(folder) / "local_app"
            order: list[str] = []
            orig_write = launcher._write_crash_file

            def tracked_write(title, text):
                order.append("write_crash")
                return orig_write(title, text)

            def tracked_box(title, text, flags=0x10, *, argv=None):
                order.append("messagebox")
                return True

            with patch.dict(os.environ, {"LOCALAPPDATA": str(local_app), "SHOPMAP_HEADLESS": "0"}), \
                 patch.object(settings, "log_dir", return_value=ws_logs), \
                 patch.object(launcher, "_write_crash_file", side_effect=tracked_write), \
                 patch.object(launcher, "_show_win32_messagebox", side_effect=tracked_box):
                launcher._fatal("测试致命错误", "traceback details", argv=["一键分发工具.exe"])

            self.assertEqual(order, ["write_crash", "messagebox"])
            ws_files = list(ws_logs.glob("crash_*.log"))
            local_files = list((local_app / "ShopMap" / "logs").glob("crash_*.log"))
            self.assertEqual(len(ws_files), 1)
            self.assertEqual(len(local_files), 1)

            # 严苛校验：所有 CLI 参数（--recheck-tmall / --import-materials / --selftest / --apply-update）
            # 均判定为无头且 MessageBoxW mock 严格 assert_not_called()
            for cli_argv in (
                ["一键分发工具.exe", "--recheck-tmall"],
                ["一键分发工具.exe", "--import-materials", "foo"],
                ["一键分发工具.exe", "--selftest"],
                ["一键分发工具.exe", "--apply-update", "plan.json"],
            ):
                self.assertTrue(launcher._is_headless_env(cli_argv), cli_argv)
                self.assertTrue(app_main._is_headless_argv(cli_argv), cli_argv)
                fake_user32 = SimpleNamespace(MessageBoxW=Mock())
                with patch.dict(os.environ, {"LOCALAPPDATA": str(local_app), "SHOPMAP_HEADLESS": "0"}), \
                     patch.object(settings, "log_dir", return_value=ws_logs), \
                     patch.object(ctypes, "WinDLL", return_value=fake_user32):
                    launcher._fatal("无头CLI错误", "detail", argv=cli_argv)
                fake_user32.MessageBoxW.assert_not_called()

            # 超过 20 份自动清理保留最新 20 份
            with patch.dict(os.environ, {"LOCALAPPDATA": str(local_app), "SHOPMAP_HEADLESS": "1"}), \
                 patch.object(settings, "log_dir", return_value=ws_logs):
                for i in range(25):
                    launcher._write_crash_file(f"批量{i}", f"body-{i}")
            self.assertLessEqual(len(list(ws_logs.glob("crash_*.log"))), 20)
            self.assertLessEqual(len(list((local_app / "ShopMap" / "logs").glob("crash_*.log"))), 20)

    def test_main_run_entry_passes_argv_catches_crash_and_writes_crash_log(self):
        with _temp_dir() as folder:
            local_app = Path(folder) / "local_app"
            ws_logs = Path(folder) / "ws_logs"
            orig_excepthook = sys.excepthook
            orig_thread_hook = threading.excepthook
            received_argv: list = []

            def fake_main(argv=None):
                received_argv.append(argv)
                raise RuntimeError("boom-at-entry")

            fake_user32 = SimpleNamespace(MessageBoxW=Mock())
            try:
                with patch.dict(os.environ, {"LOCALAPPDATA": str(local_app), "SHOPMAP_HEADLESS": "0"}), \
                     patch.object(settings, "log_dir", return_value=ws_logs), \
                     patch.object(ctypes, "WinDLL", return_value=fake_user32), \
                     patch.object(launcher, "main", side_effect=fake_main):
                    rc = app_main.run_entry(["一键分发工具.exe", "--recheck-tmall"])
                self.assertEqual(rc, 1)
                self.assertEqual(received_argv, [["一键分发工具.exe", "--recheck-tmall"]])
                fake_user32.MessageBoxW.assert_not_called()
                crashes = list(ws_logs.glob("crash_*.log"))
                self.assertEqual(len(crashes), 1)
                self.assertIn("boom-at-entry", crashes[0].read_text(encoding="utf-8"))
            finally:
                sys.excepthook = orig_excepthook
                threading.excepthook = orig_thread_hook
                try:
                    faulthandler.disable()
                except Exception:
                    pass
                if app_main._FAULT_LOG_FH is not None:
                    app_main._FAULT_LOG_FH.close()
                    app_main._FAULT_LOG_FH = None


class TestSettingsAndStateResilience(unittest.TestCase):
    def test_work_dir_cache_concurrent_single_probe_and_localappdata_switch(self):
        with _temp_dir() as folder:
            app1 = Path(folder) / "app1"
            app1.mkdir()
            local1 = Path(folder) / "local1"
            local2 = Path(folder) / "local2"
            settings.reset_work_dir_cache()
            try:
                # 8 线程冷启动并发调用 work_dir()，仅触发 1 次 _writable 探测
                barrier = threading.Barrier(8)
                results: list[Path] = []
                lock = threading.Lock()
                orig_writable = settings._writable
                probe_calls = {"n": 0}

                def slow_writable(p):
                    probe_calls["n"] += 1
                    time.sleep(0.03)
                    return orig_writable(p)

                def worker():
                    barrier.wait()
                    d = settings.work_dir()
                    with lock:
                        results.append(d)

                with patch.object(settings, "app_dir", return_value=app1), \
                     patch.object(settings, "_writable", side_effect=slow_writable):
                    threads = [threading.Thread(target=worker) for _ in range(8)]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join(5)
                self.assertEqual(probe_calls["n"], 1)
                self.assertEqual(set(results), {app1 / "data"})

                # 真实切换 LOCALAPPDATA 环境变量（不可写 app_dir 回退路径），绝不读脏缓存
                with patch.object(settings, "app_dir", return_value=app1), \
                     patch.object(settings, "_writable", return_value=False):
                    with patch.dict(os.environ, {"LOCALAPPDATA": str(local1)}):
                        d1 = settings.work_dir()
                    with patch.dict(os.environ, {"LOCALAPPDATA": str(local2)}):
                        d2 = settings.work_dir()
                self.assertEqual(d1, local1 / "ShopMapUpdater" / "data")
                self.assertEqual(d2, local2 / "ShopMapUpdater" / "data")
            finally:
                settings.reset_work_dir_cache()

    def test_writable_retries_probe_unlink_permission_error(self):
        with _temp_dir() as folder:
            target = Path(folder) / "data"
            orig_unlink = Path.unlink
            attempts = {"n": 0}

            def flaky_unlink(path_obj, *args, **kwargs):
                if path_obj.name.startswith(".write_test-"):
                    attempts["n"] += 1
                    if attempts["n"] <= 2:
                        raise PermissionError(13, "av lock")
                return orig_unlink(path_obj, *args, **kwargs)

            with patch.object(Path, "unlink", flaky_unlink), \
                 patch.object(settings.time, "sleep"):
                self.assertTrue(settings._writable(target))
            self.assertEqual(attempts["n"], 3)
            self.assertEqual(list(target.glob(".write_test-*")), [])

    def test_corrupt_update_mirror_non_string_paths_and_json_states_fallback_safely(self):
        with _temp_dir() as folder:
            root = Path(folder)
            mirror_file = root / "office-update-source.txt"
            mirror_file.write_bytes(b"\xff\xfe\x80\x81")
            with patch.object(settings, "app_dir", return_value=root):
                self.assertEqual(settings._load_update_mirror({}), "")
            with patch.object(settings, "app_dir", return_value=root), \
                 patch.object(Path, "read_text", side_effect=PermissionError("denied")):
                self.assertEqual(settings._load_update_mirror({}), "")

            # settings.json is_file() 遇到 PermissionError 不抛错
            with patch.object(settings, "app_dir", return_value=root), \
                 patch.object(Path, "is_file", side_effect=PermissionError("stat denied")):
                self.assertEqual(settings._load_settings(), {})

            # mpau_dir / ffmpeg 为非字符串（数字/列表）时不崩 Path(...)
            with patch.object(settings, "_SETTINGS", {"mpau_dir": 12345, "ffmpeg": ["bad"]}):
                self.assertIsInstance(settings.mpau_dir(), Path)
                self.assertIsInstance(settings.ffmpeg_exe(), Path)

            bad_payloads = ["null", "[]", '"str"', "123", "{broken json", ""]
            for payload in bad_payloads:
                s_file = root / "settings.json"
                s_file.write_text(payload, encoding="utf-8")
                with patch.object(settings, "app_dir", return_value=root):
                    self.assertEqual(settings._load_settings(), {}, payload)

                u_file = root / "updater_state.json"
                u_file.write_text(payload, encoding="utf-8")
                with patch.object(map_gui, "STATE_FILE", u_file):
                    self.assertEqual(map_gui._load_state(), {}, payload)

                i_file = root / "importer_state.json"
                i_file.write_text(payload, encoding="utf-8")
                with patch.object(importer_gui, "STATE", i_file):
                    self.assertEqual(importer_gui._load_state(), {}, payload)


@unittest.skipUnless(os.name == "nt", "Windows Job Object 专项")
class TestOwnedProcessAndLocalStopIsolation(unittest.TestCase):
    def setUp(self):
        self._sandbox = Path(self.enterContext(_temp_dir()))
        self.enterContext(patch.object(runlog, "log_dir", return_value=self._sandbox / "runlogs"))
        self.enterContext(patch.object(runlog, "_SESSION_FILE", None))
        self.enterContext(patch.object(diag, "log_dir", return_value=self._sandbox / "diaglogs"))
        self.enterContext(patch.object(diag, "_desktop_folder", return_value=self._sandbox / "fake_desktop"))

    def test_cleanup_error_in_worker_never_sets_global_workers_stop(self):
        jobs = Workers()
        observed = {"task_stopping": None, "raised": False}

        def work():
            try:
                owned_process.run([sys.executable, "-c", "pass"], timeout=3, creationflags=0x08000000)
            except owned_process.ProcessCleanupError:
                observed["raised"] = True
                observed["task_stopping"] = stopping()

        try:
            with patch.object(owned_process._WinJob, "finish", side_effect=OSError("模拟 Job 清理失败")):
                t = jobs.start(work, name="模拟任务")
                t.join(5)
            self.assertTrue(observed["raised"])
            self.assertTrue(observed["task_stopping"])
            self.assertFalse(jobs.stop.is_set())
            self.assertTrue(owned_process.pending_errors())

            ran = threading.Event()
            t2 = jobs.start(ran.set, name="后续正常任务")
            self.assertIsNotNone(t2)
            t2.join(3)
            self.assertTrue(ran.is_set())
        finally:
            owned_process.retry_cleanup()

    def test_update_notice_blocks_install_when_pending_cleanup_exists(self):
        app = SimpleNamespace(
            workers=Workers(), _foot_busy=False, env_step=SimpleNamespace(_busy=False),
            tab_map=SimpleNamespace(running=False), tab_import=SimpleNamespace(running=False),
            sched_step=SimpleNamespace(_busy=False),
            review_step=SimpleNamespace(saving=False, _loading=False, _changed=lambda: []),
            tab_publish=SimpleNamespace(running=False, _loading=False), grab_current=lambda: None,
            close_controller=Mock(), destroy=Mock(),
        )
        notice = UpdateNotice.__new__(UpdateNotice)
        notice.app, notice.package, notice.release = app, Path("fake-update.exe"), object()
        notice.state, notice.error, notice.visible = "ready", "", False
        notice.render = Mock()
        try:
            with patch.object(owned_process._WinJob, "finish", side_effect=OSError("残留进程未确认")):
                with self.assertRaises(owned_process.ProcessCleanupError):
                    owned_process.run([sys.executable, "-c", "pass"], timeout=3, creationflags=0x08000000)
                with patch.object(software_update, "launch_update") as install:
                    notice.install()
                install.assert_not_called()
                app.close_controller.dispose.assert_not_called()
                app.destroy.assert_not_called()
                self.assertEqual(notice.state, "error")
                self.assertIn("清理未确认", notice.error)
                self.assertTrue(notice.visible)
        finally:
            owned_process.retry_cleanup()

    def test_startup_runtime_status_cleanup_error_does_not_paralyze_recheck_worker(self):
        jobs = Workers()
        result = {"status": None, "stopping_after": None, "after_checkpoint": False}

        def startup_recheck():
            result["status"] = pub_login.runtime_status()
            result["stopping_after"] = stopping()
            checkpoint()
            result["after_checkpoint"] = True

        try:
            with patch.object(pub_login, "mpau_prefix", return_value=[sys.executable, "-c", "pass"]), \
                 patch.object(pub_login, "mpau_dir", return_value=Path.cwd()), \
                 patch.object(owned_process._WinJob, "finish", side_effect=OSError("模拟启动自检清理失败")):
                t = jobs.start(startup_recheck, name="环境自检")
                t.join(5)
            self.assertFalse(jobs.stop.is_set())
            self.assertFalse(result["stopping_after"])
            self.assertTrue(result["after_checkpoint"])
            self.assertIsNotNone(result["status"])
            self.assertFalse(result["status"][0])
        finally:
            owned_process.retry_cleanup()

    def test_importer_write_plan_local_workstopped_recovers_busy_without_replay(self):
        jobs = Workers()
        sched_step = SimpleNamespace(
            _busy=True,
            writing=True,
            _plan_written=False,
            _pv_payload=({"base_date": "2026-12-30", "days": ["2026-12-30"]}, {}),
            btn_plan=SimpleNamespace(state=Mock()),
            btn_write=SimpleNamespace(state=Mock(), set_text=Mock()),
            summary=SimpleNamespace(configure=Mock()),
        )

        def set_busy(label, *, writing=False):
            sched_step._busy = bool(label)
            sched_step.writing = writing
            st = ["disabled"] if label else ["!disabled"]
            sched_step.btn_plan.state(st)
            sched_step.btn_write.state(st)
            sched_step.btn_write.set_text(label or "写入钉钉表格 →")

        sched_step._set_busy = set_busy
        app = SimpleNamespace(
            workers=jobs,
            sched_step=sched_step,
            status=Mock(),
            status_done=Mock(),
            after=Mock(),
        )
        step = importer_gui.ImportStep.__new__(importer_gui.ImportStep)
        step.app = app
        step.q = queue.Queue()
        step.log = SimpleNamespace(insert=Mock(), see=Mock())
        step.img_var = SimpleNamespace(get=lambda: True)
        step.ai_var = SimpleNamespace(get=lambda: False)

        # 模拟 _media 阶段触发局部取消（全局 workers.stop 未置位）-> checkpoint() 抛 WorkStopped
        media_calls = {"n": 0}

        def fake_media(*_args, **_kwargs):
            media_calls["n"] += 1
            lifecycle.stop_current_work()
            checkpoint()
            return {}

        step._media = fake_media
        plan = [{"recordId": "rec1", "款号": "KF1", "待补主图": True, "day": "2026-12-30"}]
        with patch.object(importer_gui.pb, "write_reviewed_plan") as write_plan, \
             patch.object(ui_mode, "warn") as warn_box:
            step._write_plan(plan, {"rec1": {"tmall": True}}, [], ai_pairs=[], scanned_items=[])
            for t in tuple(jobs._threads):
                t.join(5)
            # 消费队列恢复 UI 状态
            step._poll()

        self.assertEqual(media_calls["n"], 1)  # 绝不自动重放
        write_plan.assert_not_called()
        self.assertFalse(jobs.stop.is_set())
        self.assertFalse(sched_step._busy)
        self.assertFalse(sched_step.writing)
        sched_step.btn_plan.state.assert_called_with(["!disabled"])
        sched_step.btn_write.state.assert_called_with(["!disabled"])
        warn_box.assert_called_once()
        self.assertIn("待核对", warn_box.call_args.args[2])


class TestThemeSafety(unittest.TestCase):
    def test_apply_icon_returns_immediately_when_no_icon_and_cancels_on_destroy(self):
        fake_win = SimpleNamespace(
            iconbitmap=Mock(),
            after=Mock(),
            winfo_children=Mock(return_value=[]),
        )
        with patch.object(T, "icon_path", return_value=None):
            T.apply_icon(fake_win)
        fake_win.iconbitmap.assert_not_called()
        fake_win.after.assert_not_called()
        self.assertFalse(getattr(fake_win, "_icon_watch", False))

        # icon_path 抛异常也安全降级
        with patch.object(T, "icon_path", side_effect=OSError("bad path")):
            T.apply_icon(fake_win)
        fake_win.after.assert_not_called()

        # 有图标时：跳过 overrideredirect 无边框 Toplevel，并在销毁时取消 after 任务
        root = tk.Tk()
        root.withdraw()
        try:
            borderless = tk.Toplevel(root)
            borderless.withdraw()
            borderless.overrideredirect(True)
            borderless.iconbitmap = Mock()
            scheduled: list = []
            with patch.object(T, "icon_path", return_value=Path("fake.ico")), \
                 patch.object(root, "iconbitmap"), \
                 patch.object(root, "after", side_effect=lambda _d, fn: (scheduled.append(fn), "icon-job-1")[1]):
                T.apply_icon(root)
            self.assertEqual(len(scheduled), 1)
            self.assertEqual(getattr(root, "_icon_watch_job", None), "icon-job-1")
            with patch.object(root, "after", return_value="icon-job-2"):
                scheduled[0]()
            borderless.iconbitmap.assert_not_called()
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass

    def test_card_and_vscroll_on_cfg_after_destroy_and_no_global_wheel_leak(self):
        root = tk.Tk()
        root.withdraw()
        try:
            card = T.Card(root, radius=12, pad=4)
            vscroll = T.VScroll(root)
            root.update_idletasks()
            base_binding = root.bind_all("<MouseWheel>")
            card.destroy()
            vscroll.destroy()
            card._on_cfg()
            card._sync_req()
            vscroll._on_cfg(SimpleNamespace(width=300))
            vscroll._on_cfg(None)
            vscroll._sync()
            vscroll._after_sync()
            vscroll._draw_track()

            # 反复创建/销毁 VScroll 10 次，全局 <MouseWheel> 绑定不得增长且实例集合归零
            for _ in range(10):
                vs = T.VScroll(root)
                root.update_idletasks()
                vs.destroy()
            after_binding = root.bind_all("<MouseWheel>")
            self.assertEqual(after_binding, base_binding)
            self.assertEqual(len(T._VSCROLL_INSTANCES), 0)
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass


_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAAI0lEQVR4nGPMiXnOQApgIkk1w6gG4gATkergYFQDMYDkUAIAWHIBz7fl0J0AAAAASUVORK5CYII="
)


def _sample_sched_res(count: int = 2) -> dict:
    plan = []
    for i in range(count):
        kh = f"K{i + 1:03d}"
        plan.append({
            "recordId": f"rec_{i + 1}",
            "排序": i + 1,
            "款号": kh,
            "标题": f"测试标题 {kh}",
            "视频": f"E:/fake/{kh}.mp4",
            "day": 1,
            "text": f"2030-06-01 09:{i * 30:02d}",
            "光合可发": True,
            "抖音可发": True,
            "关键词": "",
        })
    return {
        "base_date": "2030-06-01",
        "per_day": count,
        "days": [{"label": "第 1 天", "folder": "E:/fake/day1", "count": count}],
        "plan": plan,
    }


class TestModalAndWriteLifecycleSafety(unittest.TestCase):
    """元凶 B（PhotoImage/tkapp 跨线程 GC 泄漏）与元凶 C（同步自毁/悬空重绘/透明窗）专项回归。"""

    def _silent_toplevels(self):
        orig_init = tk.Toplevel.__init__

        def wrapped_init(win, *args, **kwargs):
            orig_init(win, *args, **kwargs)
            try:
                win.withdraw()
            except Exception:
                pass

        return patch.object(tk.Toplevel, "__init__", wrapped_init)

    def test_sched_preview_close_zero_leak_under_gc_disabled(self):
        with _temp_dir() as folder:
            png1 = Path(folder) / "K001.png"
            png2 = Path(folder) / "K002.png"
            raw = base64.b64decode(_TINY_PNG_B64)
            png1.write_bytes(raw)
            png2.write_bytes(raw)
            imgs = {"K001": str(png1), "K002": str(png2)}

            root = tk.Tk()
            root.withdraw()
            root.plat = {"tmall": True, "douyin": True}  # type: ignore[attr-defined]
            root.toast = Mock()  # type: ignore[attr-defined]
            root.status = Mock()  # type: ignore[attr-defined]
            step_stub = SimpleNamespace(
                app=root,
                _busy=False,
                _pv_payload=None,
                inputs_changed=lambda: False,
                _set_busy=Mock(),
                import_step=SimpleNamespace(items=[], _write_plan=Mock()),
            )
            gc.collect()
            was_enabled = gc.isenabled()
            gc.disable()
            try:
                with self._silent_toplevels(), patch.object(importer_gui.platpref, "load", return_value={}):
                    pv = importer_gui.SchedPreview(step_stub, _sample_sched_res(2), imgs, ["活动A"])
                    root.update_idletasks()
                    # 确保真实创建了行与 PhotoImage 缓存
                    if not pv._img_cache:
                        pv._draw_view()
                    self.assertGreaterEqual(len(pv._img_cache), 1)
                    photo_refs = [weakref.ref(img) for img in pv._img_cache.values() if img is not None]
                    self.assertGreaterEqual(len(photo_refs), 1)
                    modal_ref = weakref.ref(pv)
                    pv.close()
                    del pv
                # 不跑 gc.collect()，直接断言主线程引用计数立即归零
                self.assertIsNone(modal_ref(), "SchedPreview.close() 后仍存在未断开引用环")
                for idx, pref in enumerate(photo_refs):
                    self.assertIsNone(pref(), f"第 {idx} 张 PhotoImage 残留在循环垃圾中，未在主线程归零")
            finally:
                if was_enabled:
                    gc.enable()
                try:
                    root.destroy()
                except tk.TclError:
                    pass

    def test_sched_preview_write_defers_close_and_blocks_double_click(self):
        with _temp_dir() as folder:
            png1 = Path(folder) / "K001.png"
            png1.write_bytes(base64.b64decode(_TINY_PNG_B64))
            root = tk.Tk()
            root.withdraw()
            root.plat = {"tmall": True, "douyin": True}  # type: ignore[attr-defined]
            root.toast = Mock()  # type: ignore[attr-defined]
            root.status = Mock()  # type: ignore[attr-defined]
            photo_refs: list[weakref.ReferenceType] = []
            modal_box: dict[str, object] = {"ref": None, "checked": False}

            def _verify_inside_write_plan(*_args, **_kwargs):
                modal_ref_now = modal_box["ref"]
                self.assertIsNotNone(modal_ref_now)
                self.assertIsNone(modal_ref_now(), "调用 _write_plan 瞬间 SchedPreview 尚未释放")
                for idx, pref in enumerate(photo_refs):
                    self.assertIsNone(pref(), f"调用 _write_plan 瞬间第 {idx} 张 PhotoImage 未归零")
                modal_box["checked"] = True

            write_plan_mock = Mock(side_effect=_verify_inside_write_plan)
            set_busy_mock = Mock()
            step_stub = SimpleNamespace(
                app=root,
                _busy=False,
                _pv_payload=None,
                inputs_changed=lambda: False,
                _set_busy=set_busy_mock,
                import_step=SimpleNamespace(items=["scan-item"], _write_plan=write_plan_mock),
            )
            gc.collect()
            was_enabled = gc.isenabled()
            gc.disable()
            try:
                with self._silent_toplevels(), patch.object(importer_gui.platpref, "load", return_value={}):
                    pv = importer_gui.SchedPreview(step_stub, _sample_sched_res(1), {"K001": str(png1)}, ["活动A"])
                    root.update_idletasks()
                    if not pv._img_cache:
                        pv._draw_view()
                    photo_refs.extend(weakref.ref(img) for img in pv._img_cache.values() if img is not None)
                    self.assertGreaterEqual(len(photo_refs), 1)
                    modal_ref = weakref.ref(pv)
                    modal_box["ref"] = modal_ref

                    # 模拟在 T.Btn <Button-1> 回调中点击「写入表格」
                    pv.btn_write._click()
                    # 回调返回前弹窗绝不能被同步暴力销毁，且写入尚未启动
                    self.assertTrue(T._alive(pv))
                    self.assertEqual(write_plan_mock.call_count, 0)

                    # 连点第二次绝不能触发重复写表
                    pv._write()
                    self.assertEqual(write_plan_mock.call_count, 0)

                    # 退出回调栈后泵完 idle，弹窗安全 close() 且仅调用 1 次 _write_plan()
                    del pv
                    root.update_idletasks()
                    root.update()
                    self.assertTrue(modal_box["checked"], "_write_plan 内部未执行 0 泄漏断言")
                    self.assertIsNone(modal_ref(), "after_idle 完成后 SchedPreview 未释放")
                    for pref in photo_refs:
                        self.assertIsNone(pref(), "写入启动前 PhotoImage 未全部在主线程归零")
                    self.assertEqual(write_plan_mock.call_count, 1)
                    self.assertEqual(set_busy_mock.call_count, 1)
            finally:
                if was_enabled:
                    gc.enable()
                try:
                    root.destroy()
                except tk.TclError:
                    pass

    def test_modal_pad_zero_skips_transparentcolor_and_cancels_jobs_on_close(self):
        root = tk.Tk()
        root.withdraw()
        root.plat = {"tmall": True, "douyin": True}  # type: ignore[attr-defined]
        root.toast = Mock()  # type: ignore[attr-defined]
        root.status = Mock()  # type: ignore[attr-defined]
        try:
            with self._silent_toplevels():
                m = T.Modal(root, 420, 300, mask=False, pad=0, title="测试弹窗")
                self.assertFalse(m._use_transparent)
                self.assertEqual(str(m.attributes("-transparentcolor")), "")
                self.assertEqual(m.cget("bg"), T.CARD)
                self.assertEqual(m.cv.cget("bg"), T.CARD)

                # show() 在无可见闪烁下调度 _draw_job，close() 必须先 after_cancel 并置 None
                cancelled: list[str] = []
                orig_cancel = m.after_cancel

                def track_cancel(job_id):
                    cancelled.append(job_id)
                    return orig_cancel(job_id)

                with patch.object(m, "deiconify"), patch.object(m, "lift"), patch.object(m, "grab_set"), \
                     patch.object(m, "after_cancel", side_effect=track_cancel):
                    m.show()
                    draw_job = m._draw_job
                    self.assertIsNotNone(draw_job)
                    m.close()
                self.assertIn(draw_job, cancelled)
                self.assertIsNone(m._draw_job)

                # SchedPreview.close() 必须取消挂起的 _view_job 并置 None
                step_stub = SimpleNamespace(
                    app=root, _busy=False, _pv_payload=None,
                    inputs_changed=lambda: False, _set_busy=Mock(),
                    import_step=SimpleNamespace(items=[], _write_plan=Mock()),
                )
                with patch.object(importer_gui.platpref, "load", return_value={}):
                    pv = importer_gui.SchedPreview(step_stub, _sample_sched_res(1), {}, [])
                view_job = pv._view_job
                self.assertIsNotNone(view_job)
                pv_cancelled: list[str] = []
                orig_pv_cancel = pv.after_cancel

                def track_pv_cancel(job_id):
                    pv_cancelled.append(job_id)
                    return orig_pv_cancel(job_id)

                with patch.object(pv, "after_cancel", side_effect=track_pv_cancel):
                    pv.close()
                self.assertIn(view_job, pv_cancelled)
                self.assertIsNone(pv._view_job)
                # 关闭后重入 _draw_view / _PlanRow.redraw 必须静默安全返回
                pv._draw_view()
                prow = importer_gui._PlanRow(root, _sample_sched_res(1)["plan"][0], False, 0)
                prow.destroy()
                prow.redraw()
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass

    def test_theme_measure_and_apply_icon_release_root_without_gc(self):
        gc.collect()
        before = len(T._MEASURE_CACHE)
        was_enabled = gc.isenabled()
        gc.disable()
        try:
            root = tk.Tk()
            root.withdraw()
            root_ref = weakref.ref(root)

            w1 = T.text_w("钉钉排期宽度测试", T.f(12))
            w2 = T._measure(root.tk, "直传tkapp不缓存", T.f(12))
            self.assertGreater(w1, 0)
            self.assertGreater(w2, 0)
            self.assertIn(root, T._MEASURE_CACHE)

            with patch.object(T, "icon_path", return_value=Path("fake.ico")), \
                 patch.object(root, "iconbitmap"):
                T.apply_icon(root)
            self.assertIsNotNone(getattr(root, "_icon_watch_job", None))

            root.destroy()
            del root
            # 不跑 gc.collect()，验证 _MEASURE_CACHE 和 apply_icon 均零强引用持有 root/tkapp
            self.assertIsNone(root_ref(), "root 被 theme._MEASURE_CACHE 或 apply_icon 闭包强引用泄漏")
            self.assertEqual(len(T._MEASURE_CACHE), before)
        finally:
            if was_enabled:
                gc.enable()

    def test_lightbox_datepicker_review_and_publish_cleanup_guards(self):
        with _temp_dir() as folder:
            png = Path(folder) / "cover.png"
            png.write_bytes(base64.b64decode(_TINY_PNG_B64))
            root = tk.Tk()
            root.withdraw()
            try:
                with self._silent_toplevels():
                    # 1) DatePicker.close() 释放 _over 字体对象
                    var = tk.StringVar(root, value="2030-06-01")
                    with patch.object(tk.Toplevel, "grab_set"):
                        dp = datepicker.DatePicker(root, var)
                    over_ref = weakref.ref(dp._over)
                    dp.close()
                    self.assertIsNone(dp._over)
                    self.assertIsNone(over_ref())

                    # 2) LightBox.close() 释放 _img PhotoImage
                    fake_step = SimpleNamespace(_day_rows=[{"款号": "K001", "视频": ""}], _lightbox=Mock())
                    with patch.object(review_gui.thumbs, "cover", return_value=png), \
                         patch.object(tk.Toplevel, "grab_set"):
                        lb = review_gui.LightBox(root, fake_step, 0, {"款号": "K001", "视频": ""})
                    img_ref = weakref.ref(lb._img)
                    lb.close()
                    self.assertIsNone(lb._img)
                    self.assertIsNone(img_ref())

                # 3) ReviewStep._remove_editor 释放 photo/StringVar，_empty 取消 _view_job，_render_view 判活
                vscroll = T.VScroll(root)
                rev = review_gui.ReviewStep.__new__(review_gui.ReviewStep)
                rev.rows = vscroll
                rev._day_rows = []
                rev._widgets = []
                rev._view_job = vscroll.after_idle(lambda: None)
                rev._empty("空状态")
                self.assertIsNone(rev._view_job)

                frm = tk.Frame(vscroll.inner)
                tv = tk.StringVar(root, value="标题")
                tp = tk.StringVar(root, value="话题")
                tr1 = tv.trace_add("write", lambda *_: None)
                tr2 = tp.trace_add("write", lambda *_: None)
                ph = tk.PhotoImage(master=root, file=str(png))
                ph_ref = weakref.ref(ph)
                tv_ref = weakref.ref(tv)
                editor = {"frame": frm, "photo": ph, "title_var": tv, "topic": tp,
                          "traces": [(tv, tr1), (tp, tr2)]}
                del ph, tv, tp
                review_gui.ReviewStep._remove_editor(editor)
                self.assertEqual(editor, {})
                self.assertIsNone(ph_ref())
                self.assertIsNone(tv_ref())
                vscroll.destroy()
                rev._render_view()

                # 4) PublishPanel._cancel_view_job / _draw_view / _PubRow.redraw 销毁后安全返回
                pub = publish_gui.PublishPanel.__new__(publish_gui.PublishPanel)
                pub.app = root
                pub._step = 6
                pub._day_rows = []
                pub._ui = {}
                pub.list6 = SimpleNamespace(_rows=vscroll)
                pub.list7 = SimpleNamespace(_rows=vscroll)
                pub._view_job = root.after_idle(lambda: None)
                pub._cancel_view_job()
                self.assertIsNone(pub._view_job)
                pub._draw_view()
                prow = publish_gui._PubRow(root, SimpleNamespace(checked={}, rows=[], _row_kh={}, plans={}),
                                           "rec1", {}, 0)
                prow.destroy()
                prow.redraw()
            finally:
                try:
                    root.destroy()
                except tk.TclError:
                    pass

    @unittest.skipUnless(os.name == "nt", "WindowsTray 仅在 Windows 运行")
    def test_tk_destroy_followed_by_background_tray_threads_no_tcl_async_delete(self):
        """复现完整链路：销毁含 PhotoImage/text_w/apply_icon 的 Tk 后确认主线程释放，再进入后台线程 GC 与托盘循环。"""
        with _temp_dir() as folder:
            png = Path(folder) / "K001.png"
            png.write_bytes(base64.b64decode(_TINY_PNG_B64))
            root = tk.Tk()
            root.withdraw()
            root_ref = weakref.ref(root)
            root.plat = {"tmall": True, "douyin": True}  # type: ignore[attr-defined]
            root.toast = Mock()  # type: ignore[attr-defined]
            root.status = Mock()  # type: ignore[attr-defined]
            step_stub = SimpleNamespace(
                app=root, _busy=False, _pv_payload=None,
                inputs_changed=lambda: False, _set_busy=Mock(),
                import_step=SimpleNamespace(items=[], _write_plan=Mock()),
            )
            with self._silent_toplevels(), \
                 patch.object(importer_gui.platpref, "load", return_value={}), \
                 patch.object(T, "icon_path", return_value=Path("fake.ico")), \
                 patch.object(root, "iconbitmap"):
                T.apply_icon(root)
                T.text_w("跨线程防崩溃", T.f(12))
                pv = importer_gui.SchedPreview(step_stub, _sample_sched_res(1), {"K001": str(png)}, ["活动A"])
                root.update_idletasks()
                pv.close()
                del pv
            del step_stub
            root.destroy()
            del root
            # 必须确认最后一个强引用已在主线程彻底释放，绝不假阳性
            self.assertIsNone(root_ref(), "主线程销毁后 root 仍被强引用持有")

        # 紧接着在多个后台线程里触发密集 gc.collect() + WindowsTray 启停，绝不触发 Tcl_AsyncDelete
        errs: list[BaseException] = []

        def bg_gc():
            try:
                for _ in range(5):
                    gc.collect()
            except BaseException as exc:  # noqa: BLE001
                errs.append(exc)

        threads = [threading.Thread(target=bg_gc) for _ in range(4)]
        for th in threads:
            th.start()
        env = _FakeWin32Env()
        with patch.object(ctypes, "WinDLL", side_effect=env.windll_factory), \
             patch.object(T, "icon_path", return_value=None):
            tray = WindowsTray(lambda: None, lambda: None)
            self.assertTrue(tray.alive)
            tray.close()
            self.assertFalse(tray.alive)
        for th in threads:
            th.join(timeout=5.0)
        self.assertEqual(errs, [])

    def test_p1a_sched_preview_cancel_inputs_changed_defer_fail_and_write_plan_start_fail(self):
        """P1-A GO 准入：点击写入后立即取消 / 延迟前 inputs_changed / 调度失败 / 启动线程失败 -> 0 写表且忙碌复位。"""
        root = tk.Tk()
        root.withdraw()
        root.plat = {"tmall": True, "douyin": True}  # type: ignore[attr-defined]
        root.toast = Mock()  # type: ignore[attr-defined]
        root.status = Mock()  # type: ignore[attr-defined]
        root.status_done = Mock()  # type: ignore[attr-defined]
        root.workers = Workers()  # type: ignore[attr-defined]

        def _make_step():
            write_plan_mock = Mock()
            step = SimpleNamespace(
                app=root,
                _busy=False,
                writing=False,
                _pv_payload=None,
                _changed_flag=False,
                import_step=SimpleNamespace(items=["scan-item"], _write_plan=write_plan_mock),
            )
            step.inputs_changed = lambda s=step: bool(s._changed_flag)

            def _set_busy(label, *, writing=False, s=step):
                s._busy = bool(label)
                s.writing = bool(writing) if label else False

            step._set_busy = _set_busy
            return step, write_plan_mock

        def _iter_descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from _iter_descendants(child)

        def _fire_tk_binding(widget, sequence: str) -> None:
            script = widget.bind(sequence)
            self.assertTrue(script, f"{widget} 缺少真实 {sequence} 绑定")
            m = re.search(r"\[([^\s\]]+)", script)
            self.assertIsNotNone(m, f"无法解析绑定命令: {script!r}")
            cmd = m.group(1)
            widget.tk.call(
                cmd,
                "0", "1", "0", "0", "0", "0", "0", "0", "0", "0",
                "??", "0", "Escape", "0", str(widget), "2", "0", "0", "0",
            )

        try:
            with self._silent_toplevels(), patch.object(importer_gui.platpref, "load", return_value={}):
                # 1) 点击写入后立即取消（真实 <Escape> 绑定 / 标题栏 ✕ / 底部取消按钮 / destroy）
                #    无任何 pv.close() 补偿：分别断言弹窗确实关闭、写入回调撤销且忙碌态复位
                for cancel_mode in ("escape", "close_x", "cancel_btn", "destroy"):
                    step, write_mock = _make_step()
                    pv = importer_gui.SchedPreview(step, _sample_sched_res(1), {}, [])
                    mask_top = pv.mask.top if pv.mask is not None else None
                    pv._write()
                    self.assertTrue(step._busy)
                    self.assertTrue(step.writing)
                    if cancel_mode == "escape":
                        _fire_tk_binding(pv, "<Escape>")
                    elif cancel_mode == "close_x":
                        x_labels = [
                            w for w in _iter_descendants(pv.body)
                            if isinstance(w, tk.Label) and str(w.cget("text")) == "✕"
                        ]
                        self.assertEqual(len(x_labels), 1, "未找到唯一关闭 ✕ 按钮")
                        _fire_tk_binding(x_labels[0], "<Button-1>")
                    elif cancel_mode == "cancel_btn":
                        cancel_btns = [
                            w for w in _iter_descendants(pv.body)
                            if isinstance(w, T.Btn) and getattr(w, "_text", "") == "取消"
                        ]
                        self.assertEqual(len(cancel_btns), 1, "未找到唯一取消按钮")
                        self.assertTrue(cancel_btns[0]._enabled)
                        _fire_tk_binding(cancel_btns[0], "<Button-1>")
                    else:
                        pv.destroy()
                    root.update_idletasks()
                    root.update()
                    self.assertFalse(T._alive(pv), f"cancel_mode={cancel_mode} 未真实关闭弹窗")
                    self.assertEqual(write_mock.call_count, 0, f"cancel_mode={cancel_mode} 误触发写入")
                    self.assertFalse(step._busy, f"cancel_mode={cancel_mode} 未复位 _busy")
                    self.assertFalse(step.writing, f"cancel_mode={cancel_mode} 未复位 writing")
                    if mask_top is not None:
                        self.assertFalse(T._alive(mask_top), f"cancel_mode={cancel_mode} 遗留孤立遮罩")

                # 2) _write() 排队后、after_idle 执行前 inputs_changed 变 True -> 0 写表、忙碌复位
                step, write_mock = _make_step()
                pv = importer_gui.SchedPreview(step, _sample_sched_res(1), {}, [])
                pv._write()
                step._changed_flag = True
                root.update_idletasks()
                root.update()
                self.assertEqual(write_mock.call_count, 0)
                self.assertFalse(step._busy)
                self.assertFalse(step.writing)
                self.assertFalse(T._alive(pv))

                # 3) _defer_action 调度失败 -> 绝不同步执行 fn()，0 写表，忙碌与按钮全部复位
                step, write_mock = _make_step()
                pv = importer_gui.SchedPreview(step, _sample_sched_res(1), {}, [])
                with patch.object(root, "after_idle", side_effect=tk.TclError("sched fail")), \
                     patch.object(pv, "after_idle", side_effect=tk.TclError("sched fail")):
                    pv._write()
                self.assertEqual(write_mock.call_count, 0)
                self.assertFalse(step._busy)
                self.assertFalse(step.writing)
                self.assertFalse(pv._write_scheduled)
                self.assertTrue(T._alive(pv))
                pv.close()

                # 4) ImportStep._write_plan 启动线程失败（返回 None 或抛异常） -> 0 真实写表，_busy/writing 复位
                for start_effect in (lambda *_a, **_kw: None, RuntimeError("thread boom")):
                    step, _ = _make_step()
                    step._set_busy("写入中…", writing=True)
                    step._pv_payload = ({"base_date": "2030-06-01", "days": [{"label": "第1天"}]},)
                    fake_app = SimpleNamespace(
                        sched_step=step,
                        workers=SimpleNamespace(start=Mock(side_effect=start_effect)),
                        status_done=Mock(),
                    )
                    imp = importer_gui.ImportStep.__new__(importer_gui.ImportStep)
                    imp.app = fake_app
                    imp.q = queue.Queue()
                    imp.img_var = SimpleNamespace(get=lambda: False)
                    imp.ai_var = SimpleNamespace(get=lambda: False)
                    with patch.object(importer_gui.pb, "write_reviewed_plan") as real_write:
                        imp._write_plan(
                            [{"recordId": "rec1", "day": 1}],
                            {"rec1": {"tmall": True, "douyin": False}},
                            [],
                            ai_pairs=[],
                            scanned_items=[],
                        )
                    real_write.assert_not_called()
                    self.assertFalse(step._busy)
                    self.assertFalse(step.writing)
                    fake_app.status_done.assert_called_once()
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass

    def test_p1b_update_notice_blocks_install_when_pending_injected_at_active_clear_window(self):
        """P1-B GO 准入：workers.active() 刚清空瞬间并发注入 _pending，自更新绝不启动且置 error。"""
        workers = Workers()

        class _FakePendingCall:
            error = "并发末尾清理未确认"

        injected_call = _FakePendingCall()
        orig_active = workers.active

        def racing_active():
            res = orig_active()
            # 模拟上一条后台命令在 workers.active() 清空窗口把未确认清理写入 _pending
            with owned_process._pending_lock:
                owned_process._pending.add(injected_call)
            return res

        app = SimpleNamespace(
            workers=workers, _foot_busy=False, env_step=SimpleNamespace(_busy=False),
            tab_map=SimpleNamespace(running=False), tab_import=SimpleNamespace(running=False),
            sched_step=SimpleNamespace(_busy=False),
            review_step=SimpleNamespace(saving=False, _loading=False, _changed=lambda: []),
            tab_publish=SimpleNamespace(running=False, _loading=False), grab_current=lambda: None,
            close_controller=Mock(), destroy=Mock(),
        )
        notice = UpdateNotice.__new__(UpdateNotice)
        notice.app, notice.package, notice.release = app, Path("fake-update.exe"), object()
        notice.state, notice.error, notice.visible = "ready", "", False
        notice.render = Mock()
        try:
            with patch.object(workers, "active", side_effect=racing_active), \
                 patch.object(software_update, "launch_update") as launch:
                notice.install()
            launch.assert_not_called()
            app.close_controller.dispose.assert_not_called()
            app.destroy.assert_not_called()
            self.assertEqual(notice.state, "error")
            self.assertTrue(notice.visible)
            self.assertIn("清理未确认", notice.error)
            # 门禁拒绝后必须解除准入冻结，确保后续正常任务仍可启动
            ran = threading.Event()
            t = workers.start(ran.set, name="解冻校验")
            self.assertIsNotNone(t)
            t.join(2)
            self.assertTrue(ran.is_set())
        finally:
            with owned_process._pending_lock:
                owned_process._pending.discard(injected_call)

    @unittest.skipUnless(os.name == "nt", "WindowsTray 仅在 Windows 运行")
    def test_p1c_taskbar_created_rebuild_failure_marks_dead_recovers_window_and_blocks_overlap_restart(self):
        """P1-C GO 准入：TaskbarCreated 重建失败 -> alive=False、hide 拒藏、_tick 自动恢复主窗；旧线程存活拒二次 start。"""
        env = _FakeWin32Env()
        with patch.object(ctypes, "WinDLL", side_effect=env.windll_factory), \
             patch.object(T, "icon_path", return_value=None):
            root = _SilentRoot()
            ctrl = CloseController(
                root,
                SimpleNamespace(consume_restore=lambda: False),
                pause=lambda: None,
                idle=lambda: True,
                tray_factory=lambda restore, close: WindowsTray(restore, close),
            )
            self.addCleanup(ctrl.dispose)
            tray = ctrl.tray
            self.assertIsNotNone(tray)
            self.assertTrue(tray.alive)

            # 旧线程仍在运行时二次 start() 必须直接拒绝重叠重启
            with self.assertRaises(RuntimeError):
                tray.start()

            # 隐藏主窗口进入托盘态
            self.assertTrue(ctrl.hide())
            self.assertTrue(root.hidden)

            # 让下一次 NIM_ADD 失败，并向托盘窗口投递 TaskbarCreated 消息
            orig_notify = tray.shell.Shell_NotifyIconW.side_effect

            def fail_rebuild(cmd, ptr):
                if int(cmd) == WindowsTray.NIM_ADD:
                    return 0
                return orig_notify(cmd, ptr)

            tray.shell.Shell_NotifyIconW.side_effect = fail_rebuild
            tray.user.PostMessageW(tray.hwnd, env.taskbar_msg, 0, 0)

            deadline = time.monotonic() + 2.0
            while tray.alive and time.monotonic() < deadline:
                time.sleep(0.01)

            self.assertFalse(tray.alive)
            self.assertFalse(tray._icon_added)
            self.assertTrue(tray._failed)
            self.assertIsNotNone(tray._init_error)

            # 重建失败后：_tick 立即感知托盘失效并自动恢复隐藏主窗可见
            ctrl._tick()
            self.assertFalse(root.hidden)
            self.assertIsNone(ctrl.tray)

            # 且 hide() 绝不再隐藏进死托盘
            with patch("tkinter.messagebox.showwarning") as warn:
                self.assertFalse(ctrl.hide())
            warn.assert_called_once()
            self.assertFalse(root.hidden)

    def test_p1d_catalog_and_env_local_workstopped_reset_foot_busy_and_unblock_update(self):
        """P1-D GO 准入：目录刷新与环境后台任务局部 WorkStopped / 异常必须复位 _foot_busy，不锁死自更新。"""
        from shopmap import app as app_mod

        # 1) _catalog_worker 局部 WorkStopped -> 复位 running / btn_next / _foot_busy
        jobs = Workers()
        fake_app = SimpleNamespace(
            workers=jobs,
            _foot_busy=False,
            env_step=SimpleNamespace(_busy=False),
            tab_map=SimpleNamespace(running=False),
            sched_step=SimpleNamespace(_busy=False),
            review_step=SimpleNamespace(saving=False, _loading=False, _changed=lambda: []),
            tab_publish=SimpleNamespace(running=False, _loading=False),
            grab_current=lambda: None,
            close_controller=Mock(),
            destroy=Mock(),
        )
        fake_app.status = lambda _text, _pct=None: setattr(fake_app, "_foot_busy", True)
        fake_app.status_done = lambda _text="完成", **_kw: setattr(fake_app, "_foot_busy", False)
        fake_app.after = lambda *_a, **_kw: None

        imp = importer_gui.ImportStep.__new__(importer_gui.ImportStep)
        imp.app = fake_app
        fake_app.tab_import = imp
        imp.q = queue.Queue()
        imp.running = False
        imp.log = SimpleNamespace(insert=Mock(), line=Mock())
        btn_states: list[list[str]] = []
        imp.btn_next = SimpleNamespace(state=lambda st: btn_states.append(list(st)))

        def stop_in_catalog(**_kw):
            stop_current_work()
            checkpoint()
            return 0

        with patch.object(importer_gui.mi, "refresh_catalog", side_effect=stop_in_catalog), \
             patch.object(importer_gui.ui, "warn") as warn_mock:
            imp._refresh_catalog()
            for th in list(jobs._threads):
                th.join(3)
            imp._poll()

        self.assertFalse(imp.running)
        self.assertFalse(fake_app._foot_busy)
        self.assertIn(["!disabled"], btn_states)
        warn_mock.assert_called_once()

        # 2) app.py EnvStep 全部后台入口局部 WorkStopped + 异常 _fail -> 全部复位 _foot_busy
        env_app = SimpleNamespace(
            workers=Workers(),
            _foot_busy=False,
            _ui=lambda fn: fn(),
        )
        env_app.status = lambda _text, _pct=None: setattr(env_app, "_foot_busy", True)
        env_app.status_done = lambda _text="完成", **_kw: setattr(env_app, "_foot_busy", False)

        env_step = app_mod.EnvStep.__new__(app_mod.EnvStep)
        env_step.app = env_app
        env_step._busy = False
        env_step._tmall_ok = False
        env_step._tmall_detail = ""
        env_step.log = SimpleNamespace(line=Mock())
        env_step.render = Mock()
        env_step.btn_next = SimpleNamespace(set_text=Mock(), state=Mock())

        def local_stop(*_a, **_kw):
            stop_current_work()
            checkpoint()

        with patch.object(app_mod.env_check, "login_douyin", side_effect=local_stop), \
             patch.object(app_mod.env_check, "install_browser", side_effect=local_stop), \
             patch.object(app_mod.env_check, "login_tmall", side_effect=local_stop), \
             patch.object(app_mod.env_check, "snapshot", side_effect=local_stop):
            for fn in (env_step.login_douyin, env_step.install_browser, env_step.login_tmall, env_step.recheck):
                fn()
                for th in list(env_app.workers._threads):
                    th.join(3)
                self.assertFalse(env_app._foot_busy, f"{fn.__name__} 局部取消未复位 _foot_busy")
                self.assertFalse(env_step._busy, f"{fn.__name__} 局部取消未复位 _busy")

        # _fail 路径同样必须复位 _foot_busy
        env_app.status("准备失败测试")
        self.assertTrue(env_app._foot_busy)
        with patch.object(app_mod.diag, "report_hint", return_value=""), \
             patch.object(app_mod.T, "Modal") as fake_modal, \
             patch.object(app_mod.tk, "Frame"), \
             patch.object(app_mod.tk, "Label"), \
             patch.object(app_mod.T, "Btn"):
            fake_modal.return_value = SimpleNamespace(body=object(), show=Mock(), close=Mock())
            env_step._fail("抖店扫码登录失败", RuntimeError("boom"), "提示")
        self.assertFalse(env_app._foot_busy)

        # 验证此时自更新不会被 _foot_busy 误拒
        notice = UpdateNotice.__new__(UpdateNotice)
        notice.app, notice.package, notice.release = fake_app, Path("ok.exe"), object()
        notice.state, notice.error, notice.visible = "ready", "", False
        notice.render = Mock()
        with patch.object(software_update, "launch_update") as launch:
            notice.install()
        launch.assert_called_once()

    def test_p1e_three_way_concurrent_restore_permission_denied_stat_guard_and_p2_ack_retry(self):
        """P1-E + P2-1 GO 准入：三开同周期并发均获 ACK；旧 owner+权限拒不误超时；损坏文件防误删；5次失败放弃不假ACK；ACK失败补偿。"""
        with _temp_dir() as folder:
            root_dir = Path(folder)
            inst_a = GuiInstance(root_dir)
            self.assertTrue(inst_a.acquire_or_restore())
            try:
                # 1) 同一轮询周期内 B 与 C 并发请求唤醒 -> A 一次恢复后 B、C 双双收到有效 ACK（0 误超时）
                silent = _SilentRoot()
                silent.withdraw()
                restore_calls = {"n": 0}
                orig_deiconify = silent.deiconify

                def count_restore():
                    restore_calls["n"] += 1
                    return orig_deiconify()

                silent.deiconify = count_restore
                ctrl = CloseController(
                    silent, inst_a, pause=lambda: None, idle=lambda: True, tray_factory=lambda *_: Mock(alive=True)
                )
                self.addCleanup(ctrl.dispose)

                inst_b = GuiInstance(root_dir)
                inst_c = GuiInstance(root_dir)
                tok_b = inst_b.request_restore()
                tok_c = inst_c.request_restore()
                self.assertEqual(set(inst_a.peek_restore_tokens()), {tok_b, tok_c})

                ctrl._tick()
                self.assertEqual(restore_calls["n"], 1)
                self.assertTrue(inst_b._has_ack(tok_b), "B 未收到 ACK")
                self.assertTrue(inst_c._has_ack(tok_c), "C 未收到 ACK")
                self.assertEqual(inst_a.peek_restore_tokens(), [])

                # 2) 恢复成功但 ack_restores 首次写入失败 -> 下一轮 _tick 补偿写 ACK 且不重复调 restore()
                tok_d = inst_b.request_restore()
                orig_ack_many = inst_a.ack_restores
                ack_fail_once = {"failed": False}

                def flaky_ack(tokens):
                    if not ack_fail_once["failed"]:
                        ack_fail_once["failed"] = True
                        raise PermissionError(13, "transient ack lock")
                    return orig_ack_many(tokens)

                with patch.object(inst_a, "ack_restores", side_effect=flaky_ack):
                    ctrl._tick()
                    self.assertEqual(restore_calls["n"], 2)
                    self.assertFalse(inst_b._has_ack(tok_d))
                    self.assertIn(tok_d, ctrl._pending_ack_retries)
                    ctrl._tick()
                    self.assertEqual(restore_calls["n"], 2, "补偿 ACK 不应重复弹窗口")
                    self.assertTrue(inst_b._has_ack(tok_d))
                    self.assertNotIn(tok_d, ctrl._pending_ack_retries)

                # 3) 第 5 次恢复失败记入 _abandoned_tokens 且绝不伪装成功写 ACK
                tok_e = inst_b.request_restore()
                with patch.object(ctrl, "restore", side_effect=tk.TclError("always fail")):
                    for _ in range(5):
                        ctrl._tick()
                self.assertIn(tok_e, ctrl._abandoned_tokens)
                self.assertFalse(inst_b._has_ack(tok_e), "恢复失败绝不能写假 ACK")
                # 后续 _tick 不再对已放弃 token 反复调用 restore
                with patch.object(ctrl, "restore") as no_more_restore:
                    ctrl._tick()
                no_more_restore.assert_not_called()
            finally:
                inst_a.close()

            # 4) 存在旧 gui.owner.json 但本次 acquire 永久 permission_denied -> 明确返回 permission_denied 不误超时
            (root_dir / "gui.owner.json").write_text('{"pid": 12345}', encoding="utf-8")
            perm_inst = GuiInstance(root_dir)
            def _deny_acquire(*_a, **_kw):
                perm_inst.lease.last_error = "permission_denied"
                perm_inst.lease.last_exception = PermissionError(13, "Access denied")
                return False

            with patch.object(perm_inst.lease, "acquire", side_effect=_deny_acquire):
                self.assertFalse(perm_inst.acquire_or_restore(ack_timeout=0.5))
            self.assertEqual(perm_inst.restore_status, "permission_denied")

            # 5) _read_text_retry 遇到损坏字节但期间被并发替换为合法新文件 -> 绝不误删新文件
            target = root_dir / "restore.req.concurrent"
            target.write_bytes(b"\xff\xfe\x80\x81")
            orig_read_bytes = Path.read_bytes

            def replace_during_read(p):
                data = orig_read_bytes(p)
                if p == target:
                    p.write_text("abcdef1234567890", encoding="ascii")
                return data

            with patch.object(Path, "read_bytes", autospec=True, side_effect=replace_during_read):
                from shopmap import process_state as ps_mod
                res = ps_mod._read_text_retry(target, encoding="ascii", cleanup_corrupt=True)
            self.assertEqual(res, "")
            self.assertTrue(target.exists(), "并发替换的新文件被误删")
            self.assertEqual(target.read_text(encoding="ascii"), "abcdef1234567890")

            # 6) launcher.py 嵌套 finally：即使 close_controller.dispose() 抛异常，仍必定调用 instance.close()
            fake_local = root_dir / "localapp"
            real_inst = GuiInstance(root_dir / "launch_state")
            fake_ctrl = SimpleNamespace(
                tray=None,
                dispose=Mock(side_effect=RuntimeError("dispose boom")),
            )
            fake_app = SimpleNamespace(
                workers=Workers(),
                close_controller=None,
                recheck_scheduler=None,
                _ui=lambda fn: fn(),
                mainloop=Mock(),
            )
            with patch.dict(os.environ, {"LOCALAPPDATA": str(fake_local)}), \
                 patch.object(settings, "work_dir", return_value=root_dir / "data"), \
                 patch.object(diag, "_desktop_folder", return_value=root_dir / "fake_desktop"), \
                 patch.object(diag, "report_hint", return_value=""), \
                 patch.object(process_state, "GuiInstance", return_value=real_inst), \
                 patch("shopmap.app.App", return_value=fake_app), \
                 patch("shopmap.lifecycle.CloseController", return_value=fake_ctrl), \
                 patch("shopmap.lifecycle.resolve_top_hwnd", return_value=0), \
                 patch("shopmap.publish.recheck.ensure_task"), \
                 patch("shopmap.publish.recheck.RecheckScheduler", return_value=SimpleNamespace(dispose=Mock())), \
                 patch.object(launcher, "_fatal") as fatal_mock:
                rc = launcher.main(["一键分发工具.exe"])
            self.assertEqual(rc, 1)
            fatal_mock.assert_called_once()
            self.assertIsNone(real_inst.lease.file, "dispose 异常后未释放 gui.lock")
            self.assertFalse(real_inst.owner_path.exists(), "dispose 异常后未清理 gui.owner.json")

    def test_redteam_c_review_step_empty_releases_active_editors_photo_and_stringvars_without_gc(self):
        """红队 C GO 准入：ReviewStep._empty() 在存在活动编辑器时必须在 gc.disable() 下彻底释放 PhotoImage 与 StringVar。"""
        with _temp_dir() as folder:
            png = Path(folder) / "cover.png"
            png.write_bytes(base64.b64decode(_TINY_PNG_B64))
            root = tk.Tk()
            root.withdraw()
            gc.collect()
            was_enabled = gc.isenabled()
            gc.disable()
            try:
                vscroll = T.VScroll(root)
                rev = review_gui.ReviewStep.__new__(review_gui.ReviewStep)
                rev.rows = vscroll
                rev._day_rows = [{"recordId": "r1"}]
                rev._view_job = None

                frm = tk.Frame(vscroll.inner)
                tv = tk.StringVar(root, value="测试标题")
                tp = tk.StringVar(root, value="#测试话题")
                tr1 = tv.trace_add("write", lambda *_: None)
                tr2 = tp.trace_add("write", lambda *_: None)
                ph = tk.PhotoImage(master=root, file=str(png))
                ph_ref = weakref.ref(ph)
                tv_ref = weakref.ref(tv)
                tp_ref = weakref.ref(tp)

                rev._widgets = [{
                    "index": 0,
                    "item": {"recordId": "r1"},
                    "frame": frm,
                    "photo": ph,
                    "title_var": tv,
                    "topic": tp,
                    "traces": [(tv, tr1), (tp, tr2)],
                }]
                del frm, ph, tv, tp

                rev._empty("读表失败空态")
                self.assertEqual(len(rev._widgets), 0)
                self.assertIsNone(ph_ref(), "ReviewStep._empty() 泄漏了 PhotoImage")
                self.assertIsNone(tv_ref(), "ReviewStep._empty() 泄漏了 title StringVar")
                self.assertIsNone(tp_ref(), "ReviewStep._empty() 泄漏了 topic StringVar")

                # 顺带验证 P2：VScroll 滚轮绑定记在 root 而非 Toplevel；LogBox 销毁后操作安全；PublishPanel 缩略图上限
                top = tk.Toplevel(root)
                top.withdraw()
                vs_top = T.VScroll(top)
                self.assertTrue(getattr(root, "_vscroll_wheel_bound", False))
                self.assertFalse(getattr(top, "_vscroll_wheel_bound", False))
                vs_top.destroy()
                top.destroy()

                lb = T.LogBox(root)
                lb.destroy()
                lb.insert("end", "after-destroy")
                lb.delete("1.0", "end")
                self.assertEqual(lb.get(), "")
                lb.line("safe")

                pub = publish_gui.PublishPanel.__new__(publish_gui.PublishPanel)
                pub._thumbs = {f"OLD{i}": object() for i in range(205)}
                pub._row_kh = {"r1": "KEEP1"}
                pub._thumbs["KEEP1"] = object()
                pub._cover_paths = {}
                pub._trim_thumbs()
                self.assertLessEqual(len(pub._thumbs), publish_gui.PublishPanel._THUMB_CACHE_MAX)
                self.assertIn("KEEP1", pub._thumbs)
            finally:
                if was_enabled:
                    gc.enable()
                try:
                    root.destroy()
                except tk.TclError:
                    pass

    def test_p1_1_update_notice_dispose_destroy_failure_keeps_frozen_and_force_exits(self):
        """P1-1 封口：launch_update 成功后 dispose/destroy 抛异常均保持冻结，destroy 必执行且失败走 _force_exit；launch 前/中异常则可靠解冻。"""
        def _make_notice(workers, *, dispose_effect=None, destroy_effect=None):
            app = SimpleNamespace(
                workers=workers,
                _foot_busy=False,
                env_step=SimpleNamespace(_busy=False),
                tab_map=SimpleNamespace(running=False),
                tab_import=SimpleNamespace(running=False),
                sched_step=SimpleNamespace(_busy=False),
                review_step=SimpleNamespace(saving=False, _loading=False, _changed=lambda: []),
                tab_publish=SimpleNamespace(running=False, _loading=False),
                grab_current=lambda: None,
                close_controller=SimpleNamespace(dispose=Mock(side_effect=dispose_effect)),
                destroy=Mock(side_effect=destroy_effect),
            )
            notice = UpdateNotice.__new__(UpdateNotice)
            notice.app, notice.package, notice.release = app, Path("fake-update.exe"), object()
            notice.state, notice.error, notice.visible = "ready", "", False
            notice.render = Mock()
            notice.failed = lambda msg, n=notice: (setattr(n, "state", "error"), setattr(n, "error", msg), n.render())
            return notice, app

        # 1) dispose() 抛异常、destroy() 正常：不阻断 destroy()，保持冻结，不误触发 _force_exit
        w1 = Workers()
        n1, a1 = _make_notice(w1, dispose_effect=RuntimeError("dispose boom"))
        with patch.object(software_update, "launch_update") as m_launch, \
             patch.object(update_notice, "_force_exit") as m_exit:
            n1.install()
        m_launch.assert_called_once()
        a1.close_controller.dispose.assert_called_once()
        a1.destroy.assert_called_once()
        m_exit.assert_not_called()
        self.assertIsNone(w1.start(lambda: None, name="应被冻结1"))

        # 2) dispose() 正常、destroy() 抛异常：保持冻结并触发确定性退出兜底 _force_exit(0) 一次
        w2 = Workers()
        n2, a2 = _make_notice(w2, destroy_effect=tk.TclError("destroy boom"))
        with patch.object(software_update, "launch_update") as m_launch, \
             patch.object(update_notice, "_force_exit") as m_exit:
            n2.install()
        m_launch.assert_called_once()
        a2.close_controller.dispose.assert_called_once()
        a2.destroy.assert_called_once()
        m_exit.assert_called_once_with(0)
        self.assertIsNone(w2.start(lambda: None, name="应被冻结2"))

        # 3) dispose() 与 destroy() 同时抛异常：nested finally 仍必执行 destroy()，保持冻结并触发 _force_exit(0) 一次
        w3 = Workers()
        n3, a3 = _make_notice(
            w3,
            dispose_effect=RuntimeError("dispose boom"),
            destroy_effect=RuntimeError("destroy boom"),
        )
        with patch.object(software_update, "launch_update") as m_launch, \
             patch.object(update_notice, "_force_exit") as m_exit:
            n3.install()
        m_launch.assert_called_once()
        a3.close_controller.dispose.assert_called_once()
        a3.destroy.assert_called_once()
        m_exit.assert_called_once_with(0)
        self.assertIsNone(w3.start(lambda: None, name="应被冻结3"))

        # 4) launch_update() 之前检查异常：必须通过 finally 解冻准入，不调 _force_exit
        w4 = Workers()
        n4, a4 = _make_notice(w4)
        a4.review_step._changed = Mock(side_effect=RuntimeError("precheck boom"))
        with patch.object(software_update, "launch_update") as m_launch, \
             patch.object(update_notice, "_force_exit") as m_exit:
            with self.assertRaisesRegex(RuntimeError, "precheck boom"):
                n4.install()
        m_launch.assert_not_called()
        m_exit.assert_not_called()
        ran4 = threading.Event()
        t4 = w4.start(ran4.set, name="launch前异常应解冻")
        self.assertIsNotNone(t4)
        t4.join(2)
        self.assertTrue(ran4.is_set())

        # 5) launch_update() 自身抛异常：进入 error 态、必须解冻准入，不调 dispose/destroy/_force_exit
        w5 = Workers()
        n5, a5 = _make_notice(w5)
        with patch.object(software_update, "launch_update", side_effect=OSError("launch failed")), \
             patch.object(update_notice, "_force_exit") as m_exit:
            n5.install()
        self.assertEqual(n5.state, "error")
        self.assertIn("launch failed", n5.error)
        self.assertIsNone(n5.package)
        a5.close_controller.dispose.assert_not_called()
        a5.destroy.assert_not_called()
        m_exit.assert_not_called()
        ran5 = threading.Event()
        t5 = w5.start(ran5.set, name="launch中异常应解冻")
        self.assertIsNotNone(t5)
        t5.join(2)
        self.assertTrue(ran5.is_set())

    def test_p1_2_cold_start_concurrent_restore_not_swallowed_and_reacquire_permission_denied(self):
        """P1-2 封口：A 拿锁到 _on_acquired 窗口内 B/C 并发请求绝不被吞掉或误删；重拿锁遇 permission_denied 绝不误报 timeout。"""
        with _temp_dir() as folder:
            root_dir = Path(folder)

            # 1) 预置明显早于拿锁前的陈旧请求（10 秒前，> 5s TTL），验证陈旧残留被正常清理
            stale_tok = "1111111122222222"
            stale_file = root_dir / f"restore.req.{stale_tok}"
            stale_file.write_text(stale_tok, encoding="ascii")
            stale_legacy = root_dir / "restore.request"
            stale_legacy.write_text("aaaaaaaabbbbbbbb", encoding="ascii")
            old_ns = time.time_ns() - 10_000_000_000
            os.utime(stale_file, ns=(old_ns, old_ns))
            os.utime(stale_legacy, ns=(old_ns, old_ns))

            inst_a = GuiInstance(root_dir)
            inst_b = GuiInstance(root_dir)
            inst_c = GuiInstance(root_dir)
            orig_acquire = inst_a.lease.acquire
            concurrent_tokens: dict[str, str] = {}

            def racing_acquire(*args, **kwargs):
                ok = orig_acquire(*args, **kwargs)
                if ok and not concurrent_tokens:
                    # 模拟 A 已拿到 gui.lock 但尚未执行 _on_acquired() 的冷启动竞态窗口
                    concurrent_tokens["b"] = inst_b.request_restore()
                    concurrent_tokens["c"] = inst_c.request_restore()
                return ok

            try:
                with patch.object(inst_a.lease, "acquire", side_effect=racing_acquire):
                    self.assertTrue(inst_a.acquire_or_restore())

                tok_b = concurrent_tokens["b"]
                tok_c = concurrent_tokens["c"]
                # 陈旧文件被清理，并发新请求绝未被误删或吞掉
                self.assertFalse(stale_file.exists(), "陈旧请求文件应被清理")
                self.assertTrue((root_dir / f"restore.req.{tok_b}").is_file(), "并发请求 B 被冷启动误删")
                self.assertTrue((root_dir / f"restore.req.{tok_c}").is_file(), "并发请求 C 被冷启动误删")
                self.assertEqual(set(inst_a.peek_restore_tokens()), {tok_b, tok_c})

                silent = _SilentRoot()
                silent.withdraw()
                restore_calls = {"n": 0}
                orig_deiconify = silent.deiconify

                def count_restore():
                    restore_calls["n"] += 1
                    return orig_deiconify()

                silent.deiconify = count_restore
                ctrl = CloseController(
                    silent, inst_a, pause=lambda: None, idle=lambda: True, tray_factory=lambda *_: Mock(alive=True)
                )
                self.addCleanup(ctrl.dispose)

                # 单次 _handle_restore_signal() 消费 B/C 并双双回写 ACK
                ctrl._handle_restore_signal()
                self.assertEqual(restore_calls["n"], 1)
                self.assertTrue(inst_b._has_ack(tok_b), "并发冷启动请求 B 未收到 ACK")
                self.assertTrue(inst_c._has_ack(tok_c), "并发冷启动请求 C 未收到 ACK")
                self.assertEqual(inst_a.peek_restore_tokens(), [])
            finally:
                inst_a.close()

            # 2) 重拿锁三条路径（:491 立即重拿 / :517 等待循环内重拿 / :526 末次重拿）遇 permission_denied 均精准分流
            # 2a) 死 PID 首次重拿锁遇 permission_denied
            dir_a = root_dir / "reacq_a"
            inst1 = GuiInstance(dir_a)
            (dir_a / "gui.owner.json").write_text('{"pid": 999991}', encoding="utf-8")
            calls_a = {"n": 0}

            def acquire_a(*_a, **_kw):
                calls_a["n"] += 1
                if calls_a["n"] == 1:
                    inst1.lease.last_error = "locked"
                    return False
                inst1.lease.last_error = "permission_denied"
                inst1.lease.last_exception = PermissionError(13, "reacquire denied 1")
                return False

            with patch.object(inst1.lease, "acquire", side_effect=acquire_a), \
                 patch.object(process_state, "_pid_alive", return_value=False):
                self.assertFalse(inst1.acquire_or_restore(ack_timeout=0.3, ack_poll=0.02))
            self.assertEqual(inst1.restore_status, "permission_denied")

            # 2b) 等待循环内旧进程退出后重拿锁遇 permission_denied
            dir_b = root_dir / "reacq_b"
            inst2 = GuiInstance(dir_b)
            (dir_b / "gui.owner.json").write_text('{"pid": 999992}', encoding="utf-8")
            calls_b = {"n": 0}
            pid_checks = iter([True, False, False])

            def acquire_b(*_a, **_kw):
                calls_b["n"] += 1
                if calls_b["n"] == 1:
                    inst2.lease.last_error = "locked"
                    return False
                inst2.lease.last_error = "permission_denied"
                inst2.lease.last_exception = PermissionError(13, "reacquire denied 2")
                return False

            with patch.object(inst2.lease, "acquire", side_effect=acquire_b), \
                 patch.object(process_state, "_pid_alive", side_effect=lambda _p: next(pid_checks, False)), \
                 patch.object(process_state, "_allow_set_foreground"):
                self.assertFalse(inst2.acquire_or_restore(ack_timeout=0.3, ack_poll=0.01))
            self.assertEqual(inst2.restore_status, "permission_denied")

            # 2c) 超时前末次重拿锁遇 permission_denied
            dir_c = root_dir / "reacq_c"
            inst3 = GuiInstance(dir_c)
            calls_c = {"n": 0}

            def acquire_c(*_a, **_kw):
                calls_c["n"] += 1
                if calls_c["n"] == 1:
                    inst3.lease.last_error = "locked"
                    return False
                inst3.lease.last_error = "permission_denied"
                inst3.lease.last_exception = PermissionError(13, "reacquire denied 3")
                return False

            with patch.object(inst3.lease, "acquire", side_effect=acquire_c):
                self.assertFalse(inst3.acquire_or_restore(ack_timeout=0.02, ack_poll=0.01))
            self.assertEqual(inst3.restore_status, "permission_denied")

    def test_p1_2_cross_process_handover_preserves_in_flight_request_and_cleans_expired(self):
        """跨主进程交接：拿锁前 300ms 写入的未 ACK 有效请求（含旧单槽）必须保留并完成 ACK，10s 前过期历史请求安全清理。"""
        with _temp_dir() as folder:
            root_dir = Path(folder)
            acquire_started_ns = time.time_ns()

            # 1) 拿锁前 300ms 写入、尚未 ACK 的有效独立请求与旧单槽请求
            inflight_tok = "abcdef0123456789"
            inflight_file = root_dir / f"restore.req.{inflight_tok}"
            inflight_file.write_text(inflight_tok, encoding="ascii")
            legacy_inflight_tok = "fedcba9876543210"
            legacy_file = root_dir / "restore.request"
            legacy_file.write_text(legacy_inflight_tok, encoding="ascii")
            inflight_ns = acquire_started_ns - 300_000_000
            os.utime(inflight_file, ns=(inflight_ns, inflight_ns))
            os.utime(legacy_file, ns=(inflight_ns, inflight_ns))

            # 2) 10s 前写入的过期历史请求（超过 5s 默认 TTL）
            expired_tok = "0000111122223333"
            expired_file = root_dir / f"restore.req.{expired_tok}"
            expired_file.write_text(expired_tok, encoding="ascii")
            expired_ns = acquire_started_ns - 10_000_000_000
            os.utime(expired_file, ns=(expired_ns, expired_ns))

            inst_b = GuiInstance(root_dir)
            inst_c = GuiInstance(root_dir)
            try:
                self.assertTrue(inst_c.lease.acquire())
                inst_c._on_acquired("reacquired", acquire_started_ns=acquire_started_ns, ack_timeout=1.8)

                # 10s 过期历史请求被清理且记为已处理；300ms 有效请求（含旧单槽）绝不删除、绝不误标已处理
                self.assertFalse(expired_file.exists(), "10s 前过期历史请求应被安全清理")
                self.assertTrue(inflight_file.is_file(), "拿锁前 300ms 有效请求被交接误删")
                self.assertEqual(set(inst_c.peek_restore_tokens()), {inflight_tok, legacy_inflight_tok})

                silent = _SilentRoot()
                silent.withdraw()
                restore_calls = {"n": 0}
                orig_deiconify = silent.deiconify

                def count_restore():
                    restore_calls["n"] += 1
                    return orig_deiconify()

                silent.deiconify = count_restore
                ctrl = CloseController(
                    silent, inst_c, pause=lambda: None, idle=lambda: True, tray_factory=lambda *_: Mock(alive=True)
                )
                self.addCleanup(ctrl.dispose)

                ctrl._handle_restore_signal()
                self.assertEqual(restore_calls["n"], 1)
                self.assertTrue(inst_b._has_ack(inflight_tok), "300ms 有效独立请求未收到新主进程 ACK")
                self.assertTrue(inst_b._has_ack(legacy_inflight_tok), "300ms 有效旧单槽请求未收到新主进程 ACK")
                self.assertFalse(inst_b._has_ack(expired_tok), "10s 前过期请求不应被消费或 ACK")
                self.assertEqual(inst_c.peek_restore_tokens(), [])
            finally:
                inst_c.close()

            # 3) 验证动态 ttl_ns = max(_ACTIVE_REQ_TTL_NS, (ack_timeout + 2.0)s)：ack_timeout=6.0 -> TTL=8s
            dyn_dir = root_dir / "dyn_ttl"
            dyn_dir.mkdir(parents=True, exist_ok=True)
            dyn_started_ns = time.time_ns()
            keep_tok = "1234567890abcdef"
            drop_tok = "9999888877776666"
            keep_file = dyn_dir / f"restore.req.{keep_tok}"
            drop_file = dyn_dir / f"restore.req.{drop_tok}"
            keep_file.write_text(keep_tok, encoding="ascii")
            drop_file.write_text(drop_tok, encoding="ascii")
            os.utime(keep_file, ns=(dyn_started_ns - 6_000_000_000, dyn_started_ns - 6_000_000_000))
            os.utime(drop_file, ns=(dyn_started_ns - 10_000_000_000, dyn_started_ns - 10_000_000_000))

            inst_dyn = GuiInstance(dyn_dir)
            try:
                self.assertTrue(inst_dyn.lease.acquire())
                inst_dyn._on_acquired("acquired", acquire_started_ns=dyn_started_ns, ack_timeout=6.0)
                self.assertTrue(keep_file.is_file(), "ack_timeout=6s 时 6s 前有效请求应在 8s TTL 内保留")
                self.assertFalse(drop_file.exists(), "ack_timeout=6s 时 10s 前过期请求应被清理")
                self.assertEqual(inst_dyn.peek_restore_tokens(), [keep_tok])
            finally:
                inst_dyn.close()


if __name__ == "__main__":
    unittest.main()
