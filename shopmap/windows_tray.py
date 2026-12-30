"""无额外依赖的 Windows 托盘；所有 Win32 窗口与 Shell 图标操作均归独立后台线程独占，主线程仅非阻塞排空队列。"""
from __future__ import annotations

import os
import queue
import threading


class WindowsTray:
    MESSAGE = 0x8001
    WM_NULL = 0x0000
    WM_DESTROY = 0x0002
    WM_CLOSE = 0x0010
    WM_QUIT = 0x0012
    WM_LBUTTONUP = 0x0202
    WM_LBUTTONDBLCLK = 0x0203
    WM_RBUTTONUP = 0x0205
    WM_CONTEXTMENU = 0x007B
    NIN_SELECT = 0x0400
    NIN_KEYSELECT = 0x0401

    NIM_ADD = 0
    NIM_DELETE = 2
    NIM_SETVERSION = 4

    MF_STRING = 0x0000
    MF_SEPARATOR = 0x0800
    TPM_LEFTALIGN = 0x0000
    TPM_RIGHTBUTTON = 0x0002
    TPM_BOTTOMALIGN = 0x0020
    TPM_NONOTIFY = 0x0080
    TPM_RETURNCMD = 0x0100

    CMD_RESTORE = 1001
    CMD_QUIT = 1002

    def __init__(self, restore, close, *, auto_start: bool = True, start_timeout: float = 5.0):
        if os.name != "nt":
            raise OSError("当前系统没有 Windows 托盘")
        import ctypes as C
        from ctypes import wintypes as W

        self.C, self.W = C, W
        self.restore, self.ask_close = restore, close
        self.events: "queue.Queue[str]" = queue.Queue()
        self.hwnd = None
        self.icon = None
        self.owned_icon = False
        self.atom = 0
        self.data = None
        self.callback = None
        self.taskbar_created = 0
        self._icon_added = False
        self._state_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._ready = threading.Event()
        self._init_error: BaseException | None = None
        self._closed = False
        self._failed = False
        self._thread: threading.Thread | None = None
        self._thread_id: int = 0
        self._start_seq: int = 0
        self.class_name: str = ""

        self.user = C.WinDLL("user32", use_last_error=True)
        self.shell = C.WinDLL("shell32", use_last_error=True)
        self.kernel = C.WinDLL("kernel32", use_last_error=True)
        self._proc_type = C.WINFUNCTYPE(C.c_ssize_t, W.HWND, W.UINT, W.WPARAM, W.LPARAM)

        class WindowClass(C.Structure):
            _fields_ = [
                ("style", W.UINT), ("proc", self._proc_type), ("cls_extra", C.c_int),
                ("win_extra", C.c_int), ("instance", W.HINSTANCE), ("icon", W.HICON),
                ("cursor", W.HANDLE), ("background", W.HBRUSH),
                ("menu", W.LPCWSTR), ("name", W.LPCWSTR),
            ]

        class IconData(C.Structure):
            _fields_ = [
                ("cbSize", W.DWORD), ("hWnd", W.HWND), ("uID", W.UINT),
                ("uFlags", W.UINT), ("uCallbackMessage", W.UINT), ("hIcon", W.HICON),
                ("szTip", W.WCHAR * 128), ("dwState", W.DWORD), ("dwStateMask", W.DWORD),
                ("szInfo", W.WCHAR * 256), ("uVersion", W.UINT),
                ("szInfoTitle", W.WCHAR * 64), ("dwInfoFlags", W.DWORD),
                ("guidItem", C.c_byte * 16), ("hBalloonIcon", W.HICON),
            ]

        self._WindowClass = WindowClass
        self._IconData = IconData

        def api(dll, name, result, *args):
            fn = getattr(dll, name)
            fn.restype, fn.argtypes = result, args
            return fn

        api(self.kernel, "GetModuleHandleW", W.HMODULE, W.LPCWSTR)
        api(self.kernel, "GetCurrentThreadId", W.DWORD)
        api(self.user, "RegisterClassW", W.ATOM, C.POINTER(WindowClass))
        api(self.user, "UnregisterClassW", W.BOOL, W.LPCWSTR, W.HINSTANCE)
        api(
            self.user, "CreateWindowExW", W.HWND,
            W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD,
            C.c_int, C.c_int, C.c_int, C.c_int,
            W.HWND, W.HMENU, W.HINSTANCE, W.LPVOID,
        )
        api(self.user, "DefWindowProcW", C.c_ssize_t, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
        api(self.user, "DestroyWindow", W.BOOL, W.HWND)
        api(self.user, "RegisterWindowMessageW", W.UINT, W.LPCWSTR)
        api(self.user, "LoadIconW", W.HICON, W.HINSTANCE, C.c_void_p)
        api(self.user, "LoadImageW", W.HANDLE, W.HINSTANCE, W.LPCWSTR, W.UINT, C.c_int, C.c_int, W.UINT)
        api(self.user, "DestroyIcon", W.BOOL, W.HICON)
        api(self.user, "GetMessageW", C.c_int, C.POINTER(W.MSG), W.HWND, W.UINT, W.UINT)
        api(self.user, "TranslateMessage", W.BOOL, C.POINTER(W.MSG))
        api(self.user, "DispatchMessageW", C.c_ssize_t, C.POINTER(W.MSG))
        api(self.user, "PostMessageW", W.BOOL, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
        api(self.user, "PostThreadMessageW", W.BOOL, W.DWORD, W.UINT, W.WPARAM, W.LPARAM)
        api(self.user, "PostQuitMessage", None, C.c_int)
        api(self.user, "SetForegroundWindow", W.BOOL, W.HWND)
        api(self.user, "CreatePopupMenu", W.HMENU)
        api(self.user, "AppendMenuW", W.BOOL, W.HMENU, W.UINT, C.c_size_t, W.LPCWSTR)
        api(
            self.user, "TrackPopupMenu", W.UINT,
            W.HMENU, W.UINT, C.c_int, C.c_int, C.c_int, W.HWND, C.c_void_p,
        )
        api(self.user, "DestroyMenu", W.BOOL, W.HMENU)
        api(self.user, "GetCursorPos", W.BOOL, C.POINTER(W.POINT))
        api(self.shell, "Shell_NotifyIconW", W.BOOL, W.DWORD, C.POINTER(IconData))

        self.instance = self.kernel.GetModuleHandleW(None)

        if auto_start:
            self.start(timeout=start_timeout)

    @property
    def alive(self) -> bool:
        return bool(
            not self._closed
            and not self._failed
            and self._icon_added
            and self._thread is not None
            and self._thread.is_alive()
        )

    def start(self, *, timeout: float = 5.0) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("Windows 托盘旧后台线程尚未退出，禁止同对象重叠重启")
            self._start_seq += 1
            seq = self._start_seq
            class_name = f"ShopMapTray-{os.getpid()}-{id(self)}-{seq}"
            self.class_name = class_name
            self._closed = False
            self._failed = False
            self._icon_added = False
            self._stop_event = threading.Event()
            self._ready = threading.Event()
            self._init_error = None
            stop_ev = self._stop_event
            ready_ev = self._ready
            thread = threading.Thread(
                target=self._run,
                args=(class_name, stop_ev, ready_ev),
                name=f"ShopMapTray-{id(self)}-{seq}",
                daemon=True,
            )
            self._thread = thread
            thread.start()

        if not ready_ev.wait(timeout=max(0.05, float(timeout))):
            self._failed = True
            self.close()
            raise OSError("初始化 Windows 托盘线程超时")
        if self._init_error is not None:
            err = self._init_error
            self._failed = True
            self.close()
            raise err

    def _add_in_thread(self, data) -> None:
        if not self.shell.Shell_NotifyIconW(self.NIM_ADD, self.C.byref(data)):
            raise OSError("无法创建 Windows 托盘图标")
        self._icon_added = True
        data.uVersion = 4
        if not self.shell.Shell_NotifyIconW(self.NIM_SETVERSION, self.C.byref(data)):
            self._delete_icon_in_thread(data)
            raise OSError("无法启用 Windows 托盘消息")

    def _delete_icon_in_thread(self, data) -> None:
        if self._icon_added and data is not None:
            try:
                self.shell.Shell_NotifyIconW(self.NIM_DELETE, self.C.byref(data))
            except Exception:
                pass
            self._icon_added = False

    def _show_context_menu(self, hwnd) -> None:
        hmenu = self.user.CreatePopupMenu()
        if not hmenu:
            self.events.put("quit")
            return
        try:
            self.user.AppendMenuW(hmenu, self.MF_STRING, self.CMD_RESTORE, "显示主窗口")
            self.user.AppendMenuW(hmenu, self.MF_SEPARATOR, 0, None)
            self.user.AppendMenuW(hmenu, self.MF_STRING, self.CMD_QUIT, "退出程序")
            pt = self.W.POINT()
            self.user.GetCursorPos(self.C.byref(pt))
            self.user.SetForegroundWindow(hwnd)
            flags = (
                self.TPM_LEFTALIGN
                | self.TPM_BOTTOMALIGN
                | self.TPM_RIGHTBUTTON
                | self.TPM_RETURNCMD
                | self.TPM_NONOTIFY
            )
            cmd = self.user.TrackPopupMenu(hmenu, flags, pt.x, pt.y, 0, hwnd, None)
            self.user.PostMessageW(hwnd, self.WM_NULL, 0, 0)
            if cmd == self.CMD_RESTORE:
                self.events.put("restore")
            elif cmd == self.CMD_QUIT:
                self.events.put("quit")
        finally:
            self.user.DestroyMenu(hmenu)

    def _run(self, class_name: str, stop_ev: threading.Event, ready_ev: threading.Event) -> None:
        C, W = self.C, self.W
        hwnd = None
        atom = 0
        icon = None
        owned_icon = False
        data = None
        with self._state_lock:
            self._thread_id = int(self.kernel.GetCurrentThreadId() or 0)

        def wndproc(cb_hwnd, msg, wp, lp):
            nonlocal hwnd
            if msg == self.MESSAGE:
                event = lp & 0xFFFF
                if event in (self.WM_LBUTTONUP, self.WM_LBUTTONDBLCLK, self.NIN_SELECT, self.NIN_KEYSELECT):
                    self.events.put("restore")
                elif event in (self.WM_RBUTTONUP, self.WM_CONTEXTMENU):
                    self._show_context_menu(cb_hwnd)
                return 0
            # RegisterWindowMessageW 失败返回 0；绝不可把 WM_NULL(0) 误判为 TaskbarCreated
            if self.taskbar_created and msg == self.taskbar_created and not stop_ev.is_set():
                if data is not None:
                    self._icon_added = False
                    try:
                        self._add_in_thread(data)
                    except Exception as exc:
                        self._icon_added = False
                        self._init_error = exc
                        self._failed = True
                return 0
            if msg == self.WM_CLOSE:
                self._delete_icon_in_thread(data)
                if hwnd:
                    target = hwnd
                    hwnd = None
                    with self._state_lock:
                        if self.hwnd == target:
                            self.hwnd = None
                    self.user.DestroyWindow(target)
                return 0
            if msg == self.WM_DESTROY:
                self.user.PostQuitMessage(0)
                return 0
            return self.user.DefWindowProcW(cb_hwnd, msg, wp, lp)

        callback = self._proc_type(wndproc)  # 生命周期内保留强引用
        self.callback = callback
        try:
            try:
                self.taskbar_created = int(self.user.RegisterWindowMessageW("TaskbarCreated") or 0)
                if stop_ev.is_set():
                    ready_ev.set()
                    return
                cls = self._WindowClass()
                cls.proc, cls.instance, cls.name = callback, self.instance, class_name
                atom = self.user.RegisterClassW(C.byref(cls))
                if not atom:
                    raise C.WinError(C.get_last_error())
                self.atom = atom
                if stop_ev.is_set():
                    ready_ev.set()
                    return
                hwnd = self.user.CreateWindowExW(
                    0, class_name, class_name,
                    0, 0, 0, 0, 0, None, None, self.instance, None,
                )
                if not hwnd:
                    raise C.WinError(C.get_last_error())
                with self._state_lock:
                    self.hwnd = hwnd
                if stop_ev.is_set():
                    ready_ev.set()
                    return
                from .theme import icon_path
                try:
                    path = icon_path()
                except Exception:
                    path = None
                if path:
                    icon = self.user.LoadImageW(None, str(path), 1, 16, 16, 0x10)
                    owned_icon = bool(icon)
                if not icon:
                    icon = self.user.LoadIconW(None, C.c_void_p(32512))
                self.icon, self.owned_icon = icon, owned_icon
                data = self._IconData()
                data.cbSize = C.sizeof(self._IconData)
                data.hWnd, data.uID = hwnd, 1
                data.uFlags = 1 | 2 | 4 | 0x80
                data.uCallbackMessage, data.hIcon = self.MESSAGE, icon
                data.szTip = "一键分发工具 · 点击恢复；右键菜单退出（每 30 分钟自动复查光合）"
                self.data = data
                if stop_ev.is_set():
                    ready_ev.set()
                    return
                self._add_in_thread(data)
                # 若主线程在 Shell_NotifyIconW 阻塞期间已超时关闭，立刻在后台线程内自清退出
                if stop_ev.is_set():
                    ready_ev.set()
                    return
            except BaseException as exc:
                self._init_error = exc
                self._failed = True
                ready_ev.set()
                return

            ready_ev.set()
            msg = W.MSG()
            while not stop_ev.is_set():
                ret = self.user.GetMessageW(C.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                self.user.TranslateMessage(C.byref(msg))
                self.user.DispatchMessageW(C.byref(msg))
        finally:
            self._cleanup_in_thread(class_name, hwnd, atom, icon, owned_icon, data)

    def _cleanup_in_thread(self, class_name: str, hwnd, atom, icon, owned_icon: bool, data) -> None:
        self._delete_icon_in_thread(data)
        if hwnd:
            with self._state_lock:
                if self.hwnd == hwnd:
                    self.hwnd = None
            try:
                self.user.DestroyWindow(hwnd)
            except Exception:
                pass
        if owned_icon and icon:
            try:
                self.user.DestroyIcon(icon)
            except Exception:
                pass
            if self.icon == icon:
                self.owned_icon = False
                self.icon = None
        if atom:
            try:
                ok = bool(self.user.UnregisterClassW(class_name, self.instance))
                if ok or self.C.get_last_error() == 1411:
                    if self.atom == atom:
                        self.atom = 0
            except Exception:
                pass
        if self.data is data:
            self.data = None
        with self._state_lock:
            if self._thread is threading.current_thread():
                self._thread_id = 0

    def poll(self) -> None:
        """在 Tk 主线程非阻塞消费托盘线程投递的事件。"""
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            if event == "restore":
                self.restore()
            elif event in ("quit", "close"):
                self.ask_close()

    # 兼容旧调用方名称
    pump = poll

    def close(self) -> None:
        """主线程绝不直接调用 Shell_NotifyIconW 或阻塞抢锁，只发退出消息并有限等待线程收尾。"""
        with self._state_lock:
            self._closed = True
            self._stop_event.set()
            thread = self._thread
            hwnd = self.hwnd
            tid = self._thread_id
        posted = False
        if hwnd:
            try:
                posted = bool(self.user.PostMessageW(hwnd, self.WM_CLOSE, 0, 0))
            except Exception:
                posted = False
        if not posted and tid:
            try:
                self.user.PostThreadMessageW(tid, self.WM_QUIT, 0, 0)
            except Exception:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._state_lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
                self._thread_id = 0
