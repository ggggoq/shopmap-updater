"""本机当前用户+表范围的协调文件，跨便携副本共享，不放到共享工作目录。"""
from __future__ import annotations

import errno
import getpass
import hashlib
import os
from pathlib import Path
import time
import uuid


def scope_id():
    from .settings import BASE_ID, MAIN_TABLE_ID
    return hashlib.sha256(f"{getpass.getuser()}:{BASE_ID}:{MAIN_TABLE_ID}".encode()).hexdigest()[:12]


def state_dir():
    # 固定本地位置；写不了直接报错，不能换路径绕开其他实例的锁。
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".local" / "state"))
    path = base / "ShopMap" / "lifecycle" / scope_id()
    path.mkdir(parents=True, exist_ok=True)
    return path


class FileLease:
    """操作系统字节锁；崩溃自动释放，文件留存不代表仍有进程。"""
    def __init__(self, path):
        self.path, self.file = Path(path), None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        file = self.path.open("a+b")
        try:
            file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            file.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                return False
            raise
        self.file = file
        return True

    def acquire_wait(self, *, timeout: float = 90.0, poll: float = 0.05) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            if self.acquire():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(poll)

    def release(self):
        if self.file is not None:
            file, self.file = self.file, None
            try:
                file.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(file.fileno(), fcntl.LOCK_UN)
            finally:
                file.close()


class ProcessState:
    def __init__(self, directory=None):
        self.directory = Path(directory) if directory is not None else state_dir()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.pause_path = self.directory / "recheck.paused"

    def pause(self):
        self.pause_path.write_text("等待当前复查安全收尾；正常打开程序后恢复。\n", encoding="utf-8")

    def resume(self):
        self.pause_path.unlink(missing_ok=True)

    def paused(self):
        # exists() 会吞掉部分访问错误；stat 必须让权限失败可见。
        try:
            self.pause_path.stat()
            return True
        except FileNotFoundError:
            return False

    def recheck_lease(self):
        return FileLease(self.directory / "recheck.lock")

    def dws_lease(self):
        return FileLease(self.directory / "dws.lock")

    def recheck_idle(self):
        lease = self.recheck_lease()
        if not lease.acquire():
            return False
        lease.release()
        return True


class GuiInstance:
    def __init__(self, directory=None):
        self.state = ProcessState(directory)
        self.lease = FileLease(self.state.directory / "gui.lock")
        self.request = self.state.directory / "restore.request"
        self._last = ""

    def acquire_or_restore(self):
        if self.lease.acquire():
            self._last = self._read()
            return True
        # 无端口/网络服务；主实例轮询随机令牌。丢失写权限时向调用方报错。
        temp = self.request.with_name(uuid.uuid4().hex + ".tmp")
        try:
            temp.write_text(uuid.uuid4().hex, encoding="ascii")
            temp.replace(self.request)
        finally:
            temp.unlink(missing_ok=True)
        return False

    def _read(self):
        try:
            return self.request.read_text(encoding="ascii")
        except FileNotFoundError:
            return ""

    def consume_restore(self):
        value = self._read()
        changed = value != self._last
        self._last = value
        return changed

    def close(self):
        self.lease.release()
