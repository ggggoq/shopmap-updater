"""无额外依赖的 Windows 托盘；消息仅入队，由 Tk 主线程消费。"""
from __future__ import annotations

import os
from collections import deque


class WindowsTray:
    MESSAGE = 0x8001

    def __init__(self, restore, close):
        if os.name != "nt":
            raise OSError("当前系统没有 Windows 托盘")
        import ctypes as C
        from ctypes import wintypes as W
        self.C, self.W = C, W
        self.restore, self.ask_close = restore, close
        self.events = deque()
        self.hwnd = self.icon = None
        self.owned_icon = False
        self.atom = 0
        self.user = C.WinDLL("user32", use_last_error=True)
        self.shell = C.WinDLL("shell32", use_last_error=True)
        kernel = C.WinDLL("kernel32", use_last_error=True)
        proc_type = C.WINFUNCTYPE(C.c_ssize_t, W.HWND, W.UINT, W.WPARAM, W.LPARAM)

        class WindowClass(C.Structure):
            _fields_ = [("style", W.UINT), ("proc", proc_type), ("cls_extra", C.c_int),
                        ("win_extra", C.c_int), ("instance", W.HINSTANCE), ("icon", W.HICON),
                        ("cursor", W.HANDLE), ("background", W.HBRUSH),
                        ("menu", W.LPCWSTR), ("name", W.LPCWSTR)]

        class IconData(C.Structure):
            _fields_ = [("cbSize", W.DWORD), ("hWnd", W.HWND), ("uID", W.UINT),
                        ("uFlags", W.UINT), ("uCallbackMessage", W.UINT), ("hIcon", W.HICON),
                        ("szTip", W.WCHAR * 128), ("dwState", W.DWORD), ("dwStateMask", W.DWORD),
                        ("szInfo", W.WCHAR * 256), ("uVersion", W.UINT),
                        ("szInfoTitle", W.WCHAR * 64), ("dwInfoFlags", W.DWORD),
                        ("guidItem", C.c_byte * 16), ("hBalloonIcon", W.HICON)]

        def api(dll, name, result, *args):
            fn = getattr(dll, name)
            fn.restype, fn.argtypes = result, args
            return fn
        api(kernel, "GetModuleHandleW", W.HMODULE, W.LPCWSTR)
        api(self.user, "RegisterClassW", W.ATOM, C.POINTER(WindowClass))
        api(self.user, "UnregisterClassW", W.BOOL, W.LPCWSTR, W.HINSTANCE)
        api(self.user, "CreateWindowExW", W.HWND, W.DWORD, W.LPCWSTR, W.LPCWSTR,
            W.DWORD, C.c_int, C.c_int, C.c_int, C.c_int, W.HWND, W.HMENU, W.HINSTANCE, W.LPVOID)
        api(self.user, "DefWindowProcW", C.c_ssize_t, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
        api(self.user, "DestroyWindow", W.BOOL, W.HWND)
        api(self.user, "RegisterWindowMessageW", W.UINT, W.LPCWSTR)
        api(self.user, "LoadIconW", W.HICON, W.HINSTANCE, C.c_void_p)
        api(self.user, "LoadImageW", W.HANDLE, W.HINSTANCE, W.LPCWSTR, W.UINT,
            C.c_int, C.c_int, W.UINT)
        api(self.user, "DestroyIcon", W.BOOL, W.HICON)
        api(self.user, "PeekMessageW", W.BOOL, C.POINTER(W.MSG), W.HWND, W.UINT, W.UINT, W.UINT)
        api(self.user, "TranslateMessage", W.BOOL, C.POINTER(W.MSG))
        api(self.user, "DispatchMessageW", C.c_ssize_t, C.POINTER(W.MSG))
        api(self.shell, "Shell_NotifyIconW", W.BOOL, W.DWORD, C.POINTER(IconData))
        self.taskbar_created = self.user.RegisterWindowMessageW("TaskbarCreated")
        self.instance = kernel.GetModuleHandleW(None)
        self.class_name = f"ShopMapTray-{os.getpid()}-{id(self)}"

        def wndproc(hwnd, msg, wp, lp):
            if msg == self.MESSAGE:
                event = lp & 0xffff
                if event in (0x202, 0x203, 0x400, 0x401):  # 点击/双击/键盘
                    self.events.append("restore")
                elif event in (0x205, 0x7b):
                    self.events.append("close")
                return 0
            if msg == self.taskbar_created:
                self.events.append("recreate")
                return 0
            return self.user.DefWindowProcW(hwnd, msg, wp, lp)

        self.callback = proc_type(wndproc)  # 生命周期内保留强引用
        cls = WindowClass()
        cls.proc, cls.instance, cls.name = self.callback, self.instance, self.class_name
        try:
            self.atom = self.user.RegisterClassW(C.byref(cls))
            if not self.atom:
                raise C.WinError(C.get_last_error())
            self.hwnd = self.user.CreateWindowExW(0, self.class_name, self.class_name,
                                                  0, 0, 0, 0, 0, None, None, self.instance, None)
            if not self.hwnd:
                raise C.WinError(C.get_last_error())
            from .theme import icon_path
            path = icon_path()
            if path:
                self.icon = self.user.LoadImageW(None, str(path), 1, 16, 16, 0x10)
                self.owned_icon = bool(self.icon)
            if not self.icon:
                self.icon = self.user.LoadIconW(None, C.c_void_p(32512))
            self.data = IconData()
            self.data.cbSize = C.sizeof(IconData)
            self.data.hWnd, self.data.uID = self.hwnd, 1
            self.data.uFlags = 1 | 2 | 4 | 0x80
            self.data.uCallbackMessage, self.data.hIcon = self.MESSAGE, self.icon
            self.data.szTip = "一键分发工具 · 点击恢复；右键退出（每 30 分钟自动复查光合）"
            self._add()
        except BaseException:
            self.close()
            raise

    def _add(self):
        if not self.shell.Shell_NotifyIconW(0, self.C.byref(self.data)):
            raise OSError("无法创建 Windows 托盘图标")
        self.data.uVersion = 4
        if not self.shell.Shell_NotifyIconW(4, self.C.byref(self.data)):
            raise OSError("无法启用 Windows 托盘消息")

    def pump(self):
        msg = self.W.MSG()
        while self.hwnd and self.user.PeekMessageW(self.C.byref(msg), self.hwnd, 0, 0, 1):
            self.user.TranslateMessage(self.C.byref(msg))
            self.user.DispatchMessageW(self.C.byref(msg))
        while self.events:
            event = self.events.popleft()
            if event == "restore":
                self.restore()
            elif event == "close":
                self.ask_close()
            elif event == "recreate":
                self._add()

    def close(self):
        if self.hwnd:
            if hasattr(self, "data"):
                self.shell.Shell_NotifyIconW(2, self.C.byref(self.data))
            self.user.DestroyWindow(self.hwnd)
            self.hwnd = None
        if self.owned_icon:
            self.user.DestroyIcon(self.icon)
            self.owned_icon = False
        if self.atom:
            self.user.UnregisterClassW(self.class_name, self.instance)
            self.atom = 0
