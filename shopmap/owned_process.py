"""单次外部命令的 Windows Job 归属；不按进程名或可复用 PID 清理。"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
import os
import subprocess
import threading
import time


class ProcessCleanupError(RuntimeError):
    """当前命令的后代退出尚未确认，GUI 必须保留退出门禁。"""


_pending = set()
_pending_lock = threading.Lock()


def pending_errors():
    with _pending_lock:
        return [call.error for call in _pending]


def retry_cleanup():
    with _pending_lock:
        calls = list(_pending)
    for call in calls:
        call.cleanup()
        call.close_pipes()


class _BasicLimits(C.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", C.c_int64), ("PerJobUserTimeLimit", C.c_int64),
        ("LimitFlags", W.DWORD), ("MinimumWorkingSetSize", C.c_size_t),
        ("MaximumWorkingSetSize", C.c_size_t), ("ActiveProcessLimit", W.DWORD),
        ("Affinity", C.c_size_t), ("PriorityClass", W.DWORD), ("SchedulingClass", W.DWORD),
    ]


class _IOCounters(C.Structure):
    _fields_ = [(name, C.c_uint64) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _ExtendedLimits(C.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits), ("IoInfo", _IOCounters),
        ("ProcessMemoryLimit", C.c_size_t), ("JobMemoryLimit", C.c_size_t),
        ("PeakProcessMemoryUsed", C.c_size_t), ("PeakJobMemoryUsed", C.c_size_t),
    ]


class _Accounting(C.Structure):
    _fields_ = [(name, C.c_int64) for name in (
        "TotalUserTime", "TotalKernelTime", "ThisPeriodTotalUserTime", "ThisPeriodTotalKernelTime")
    ] + [(name, W.DWORD) for name in (
        "TotalPageFaultCount", "TotalProcesses", "ActiveProcesses", "TotalTerminatedProcesses")]


class _ThreadEntry(C.Structure):
    _fields_ = [
        ("dwSize", W.DWORD), ("cntUsage", W.DWORD), ("th32ThreadID", W.DWORD),
        ("th32OwnerProcessID", W.DWORD), ("tpBasePri", W.LONG),
        ("tpDeltaPri", W.LONG), ("dwFlags", W.DWORD),
    ]


class _WinJob:
    def __init__(self):
        self.kernel = C.WinDLL("kernel32", use_last_error=True)
        def api(name, result, *args):
            fn = getattr(self.kernel, name)
            fn.restype, fn.argtypes = result, args
        api("CreateJobObjectW", W.HANDLE, W.LPVOID, W.LPCWSTR)
        api("SetInformationJobObject", W.BOOL, W.HANDLE, C.c_int, W.LPVOID, W.DWORD)
        api("QueryInformationJobObject", W.BOOL, W.HANDLE, C.c_int, W.LPVOID, W.DWORD, W.LPDWORD)
        api("AssignProcessToJobObject", W.BOOL, W.HANDLE, W.HANDLE)
        api("TerminateJobObject", W.BOOL, W.HANDLE, W.UINT)
        api("CloseHandle", W.BOOL, W.HANDLE)
        api("CreateToolhelp32Snapshot", W.HANDLE, W.DWORD, W.DWORD)
        api("Thread32First", W.BOOL, W.HANDLE, C.POINTER(_ThreadEntry))
        api("Thread32Next", W.BOOL, W.HANDLE, C.POINTER(_ThreadEntry))
        api("OpenThread", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)
        api("GetProcessIdOfThread", W.DWORD, W.HANDLE)
        api("ResumeThread", W.DWORD, W.HANDLE)
        api("WaitForSingleObject", W.DWORD, W.HANDLE, W.DWORD)
        self.handle = self.kernel.CreateJobObjectW(None, None)  # 匿名、不可继承
        if not self.handle:
            raise C.WinError(C.get_last_error())
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE，不允许 breakaway
        if not self.kernel.SetInformationJobObject(self.handle, 9, C.byref(limits), C.sizeof(limits)):
            error = C.WinError(C.get_last_error())
            self.close()
            raise error

    def assign(self, process):
        # CPython Windows Popen 保留 CreateProcess 返回的真实进程句柄，不重新按 PID 打开。
        if not self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise C.WinError(C.get_last_error())

    def resume(self, process):
        # Popen 已关闭 CreateProcess 的主线程句柄。根进程仍挂起、未运行用户代码，
        # 此时应只有主线程；遇到额外注入线程宁可拒绝，不猜测或恢复外部线程。
        snapshot = self.kernel.CreateToolhelp32Snapshot(0x4, 0)  # TH32CS_SNAPTHREAD
        if snapshot == C.c_void_p(-1).value:
            raise C.WinError(C.get_last_error())
        try:
            entry = _ThreadEntry()
            entry.dwSize = C.sizeof(entry)
            ids = []
            more = self.kernel.Thread32First(snapshot, C.byref(entry))
            if not more:
                raise C.WinError(C.get_last_error())
            while more:
                if entry.th32OwnerProcessID == process.pid:
                    ids.append(entry.th32ThreadID)
                entry.dwSize = C.sizeof(entry)
                more = self.kernel.Thread32Next(snapshot, C.byref(entry))
            if C.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                raise C.WinError(C.get_last_error())
            if len(ids) != 1:
                raise RuntimeError("无法唯一确认本次挂起进程的主线程，未恢复运行")
            thread = self.kernel.OpenThread(0x0802, False, ids[0])  # QUERY_LIMITED | SUSPEND_RESUME
            if not thread:
                raise C.WinError(C.get_last_error())
            try:
                if (self.kernel.GetProcessIdOfThread(thread) != process.pid
                        or self.kernel.WaitForSingleObject(int(process._handle), 0) != 258):
                    raise RuntimeError("本次挂起进程已结束或线程归属不符，未恢复运行")
                if self.kernel.ResumeThread(thread) != 1:
                    raise RuntimeError("本次进程主线程的挂起计数异常")
            finally:
                self.kernel.CloseHandle(thread)
        finally:
            self.kernel.CloseHandle(snapshot)

    def active_processes(self):
        info = _Accounting()
        if not self.kernel.QueryInformationJobObject(
                self.handle, 1, C.byref(info), C.sizeof(info), None):
            raise C.WinError(C.get_last_error())
        return info.ActiveProcesses

    def finish(self):
        if self.active_processes():
            if not self.kernel.TerminateJobObject(self.handle, 1):
                raise C.WinError(C.get_last_error())
        deadline = time.monotonic() + 5
        while self.active_processes():
            if time.monotonic() >= deadline:
                raise RuntimeError("Job 内仍有活跃进程，未确认清理完成")
            time.sleep(.02)

    def close(self):
        if self.handle:
            if not self.kernel.CloseHandle(self.handle):
                raise C.WinError(C.get_last_error())
            self.handle = None


class _OwnedCall:
    def __init__(self):
        self.job = _WinJob()
        self.process = None
        self.assigned = False
        self.error = ""
        self.cleaned = False

    def cleanup(self):
        if self.cleaned:
            return
        try:
            if self.process is not None and not self.assigned:
                # 加入 Job 失败：根进程还未恢复，尚不可能派生子孙。仅用它原来的句柄终止。
                if self.process.poll() is None:
                    self.process.kill()
                self.process.wait(timeout=5)
            self.job.finish()
            if self.process is not None:
                self.process.wait(timeout=5)
            self.job.close()
        except Exception as exc:
            self.error = f"本工具外部命令清理未确认：{exc}"
            with _pending_lock:
                _pending.add(self)  # 保留 Job/进程句柄用于重试，不假报全部退出。
            from .lifecycle import stop_current_work
            stop_current_work()
            raise ProcessCleanupError(self.error) from exc
        self.cleaned = True
        with _pending_lock:
            _pending.discard(self)

    def close_pipes(self):
        if self.process is not None:
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                if stream is not None:
                    stream.close()


def run(args, *, input=None, capture_output=False, timeout=None, check=False, **kwargs):
    """subprocess.run 的本项目使用子集，返回 CompletedProcess，保留 TimeoutExpired 契约。

    退出请求不强停正在提交的命令；只有命令自己结束、已有超时或异常才清其独占 Job。
    """
    if os.name != "nt":
        return subprocess.run(args, input=input, capture_output=capture_output,
                              timeout=timeout, check=check, **kwargs)
    if input is not None:
        if kwargs.get("stdin") is not None:
            raise ValueError("stdin and input arguments may not both be used")
        kwargs["stdin"] = subprocess.PIPE
    if capture_output:
        if kwargs.get("stdout") is not None or kwargs.get("stderr") is not None:
            raise ValueError("stdout and stderr arguments may not be used with capture_output")
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    kwargs["creationflags"] = kwargs.get("creationflags", 0) | 0x4  # CREATE_SUSPENDED
    call = _OwnedCall()
    try:
        proc = call.process = subprocess.Popen(args, **kwargs)
        call.job.assign(proc)
        call.assigned = True
        call.job.resume(proc)
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            remaining = .2 if deadline is None else max(0, min(.2, deadline - time.monotonic()))
            try:
                stdout, stderr = proc.communicate(input=input, timeout=remaining)
                break
            except subprocess.TimeoutExpired:
                input = None
                if proc.poll() is not None:
                    # 根命令已返回，但后代仍持有管道；先清 Job，不能被遗留管道卡住。
                    call.cleanup()
                    stdout, stderr = proc.communicate(timeout=5)
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(args, timeout) from None
        call.cleanup()
        result = subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
        if check:
            result.check_returncode()
        return result
    except BaseException as exc:
        if not isinstance(exc, ProcessCleanupError):
            call.cleanup()  # 清理失败必须覆盖“超时已清理”的假象，明确报 ProcessCleanupError。
        if isinstance(exc, subprocess.TimeoutExpired) and call.process is not None:
            exc.stdout, exc.stderr = call.process.communicate(timeout=5)
        raise
    finally:
        if call.cleaned:
            call.close_pipes()
