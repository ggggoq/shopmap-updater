"""本机当前用户+表范围的协调文件，跨便携副本共享，不放到共享工作目录。"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
import errno
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid

_TOKEN_RE = re.compile(r"^[0-9a-fA-F]{8,64}$")
_ACK_RING_LIMIT = 16
_REQ_PREFIX = "restore.req."
_HANDLED_TOKENS_LIMIT = 256
_ACTIVE_REQ_TTL_NS = 5_000_000_000


def _log_state(message: str) -> None:
    try:
        from . import runlog
        runlog.record("单实例状态", message)
    except Exception:
        pass


def _sanitize_token(raw: str) -> str:
    val = (raw or "").strip()
    return val if _TOKEN_RE.fullmatch(val) else ""


def _is_retryable_os_error(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
        return True
    return getattr(exc, "winerror", None) in (5, 32, 33)


def _is_sharing_or_lock_error(exc: OSError) -> bool:
    winerr = getattr(exc, "winerror", None)
    if winerr in (32, 33):  # ERROR_SHARING_VIOLATION / ERROR_LOCK_VIOLATION
        return True
    return exc.errno in (errno.EAGAIN, errno.EDEADLK)


def _write_atomic_text(
    path: Path,
    text: str,
    *,
    encoding: str = "utf-8",
    retries: int = 5,
    retry_delay: float = 0.03,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_text(text, encoding=encoding)
        for attempt in range(max(0, int(retries)) + 1):
            try:
                temp.replace(path)
                return
            except OSError as exc:
                if _is_retryable_os_error(exc) and attempt < retries:
                    time.sleep(retry_delay)
                    continue
                raise
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def _unlink_if_unchanged(path: Path, expected_sig: tuple[int, int] | None) -> bool:
    """仅当文件 stat(mtime_ns, size) 与损坏读取快照一致时才清理，避免误删并发替换的新文件。"""
    if expected_sig is None:
        return False
    try:
        st = path.stat()
    except OSError:
        return False
    if (st.st_mtime_ns, st.st_size) != expected_sig:
        return False
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _read_text_retry(
    path: Path,
    *,
    encoding: str = "utf-8",
    retries: int = 5,
    retry_delay: float = 0.03,
    cleanup_corrupt: bool = False,
) -> str:
    for attempt in range(max(0, int(retries)) + 1):
        before_sig: tuple[int, int] | None = None
        try:
            st = path.stat()
            before_sig = (st.st_mtime_ns, st.st_size)
            raw_bytes = path.read_bytes()
            return raw_bytes.decode(encoding)
        except FileNotFoundError:
            return ""
        except UnicodeDecodeError as exc:
            _log_state(f"协议文件解码损坏已忽略 ({path.name}): {exc}")
            if cleanup_corrupt:
                _unlink_if_unchanged(path, before_sig)
            return ""
        except OSError as exc:
            if _is_retryable_os_error(exc) and attempt < retries:
                time.sleep(retry_delay)
                continue
            raise
    return ""


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            kernel = C.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = (W.DWORD, W.BOOL, W.DWORD)
            kernel.OpenProcess.restype = W.HANDLE
            kernel.GetExitCodeProcess.argtypes = (W.HANDLE, C.POINTER(W.DWORD))
            kernel.GetExitCodeProcess.restype = W.BOOL
            kernel.CloseHandle.argtypes = (W.HANDLE,)
            kernel.CloseHandle.restype = W.BOOL
            handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return C.get_last_error() == 5  # ERROR_ACCESS_DENIED: 进程存在但无权查询
            try:
                code = W.DWORD(0)
                if not kernel.GetExitCodeProcess(handle, C.byref(code)):
                    return False
                return code.value == 259  # STILL_ACTIVE
            finally:
                kernel.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _allow_set_foreground(pid: int) -> bool:
    if os.name != "nt" or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        user32 = C.WinDLL("user32", use_last_error=True)
        user32.AllowSetForegroundWindow.argtypes = (W.DWORD,)
        user32.AllowSetForegroundWindow.restype = W.BOOL
        return bool(user32.AllowSetForegroundWindow(pid))
    except Exception:
        return False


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
        self.last_error: str = ""  # "", "busy", "permission_denied"
        self.last_exception: OSError | None = None

    def acquire(self, *, retries: int = 3, retry_delay: float = 0.08):
        self.last_error = ""
        self.last_exception = None
        total_retries = max(0, int(retries))
        for attempt in range(total_retries + 1):
            file = None
            opened = False
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                file = self.path.open("a+b")
                opened = True
                file.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if file is not None:
                    try:
                        file.close()
                    except OSError:
                        pass
                if _is_retryable_os_error(exc):
                    if attempt < total_retries:
                        time.sleep(retry_delay)
                        continue
                    self.last_exception = exc
                    if opened or _is_sharing_or_lock_error(exc):
                        self.last_error = "busy"
                    else:
                        self.last_error = "permission_denied"
                    return False
                raise
            self.file = file
            self.last_error = ""
            self.last_exception = None
            return True
        return False

    def acquire_wait(self, *, timeout: float = 90.0, poll: float = 0.05) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            if self.acquire(retries=0):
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
        if not lease.acquire(retries=0):
            return False
        lease.release()
        return True


class GuiInstance:
    def __init__(self, directory=None):
        self.state = ProcessState(directory)
        self.lease = FileLease(self.state.directory / "gui.lock")
        self.owner_path = self.state.directory / "gui.owner.json"
        self.request = self.state.directory / "restore.request"
        self.ack_path = self.state.directory / "restore.ack"
        self._last = ""
        self._handled_tokens: list[str] = []
        self._handled_set: set[str] = set()
        self._pending_ack_token = ""
        self._pending_ack_tokens: list[str] = []
        self._owns_lock = False
        self._started_at = 0.0
        self.restore_status = ""
        self.owner_info: dict | None = None
        self.last_error: str = ""

    def _req_path(self, token: str) -> Path:
        return self.state.directory / f"{_REQ_PREFIX}{token}"

    def _remember_handled(self, tok: str) -> None:
        if not tok or tok in self._handled_set:
            return
        self._handled_tokens.append(tok)
        self._handled_set.add(tok)
        while len(self._handled_tokens) > _HANDLED_TOKENS_LIMIT:
            dropped = self._handled_tokens.pop(0)
            self._handled_set.discard(dropped)

    def _list_req_files(self) -> list[Path]:
        try:
            entries = [
                p for p in self.state.directory.iterdir()
                if p.name.startswith(_REQ_PREFIX) and not p.name.endswith(".tmp")
            ]
        except OSError:
            return []

        def _sort_key(p: Path):
            try:
                return (p.stat().st_mtime_ns, p.name)
            except OSError:
                return (0, p.name)

        entries.sort(key=_sort_key)
        return entries

    def _on_acquired(
        self,
        status: str,
        *,
        acquire_started_ns: int | None = None,
        ack_timeout: float = 1.8,
    ) -> None:
        # 严格先读历史 restore.request / restore.req.* 基线，再公布 gui.owner.json，避免丢失新到达的唤醒请求；
        # 历史陈旧清理阈值与 ACK 等待期分离：仅将早于 acquire_started_ns - ttl_ns 的明显陈年残留登记为已处理并安全清理，
        # 凡仍在有效期内的未 ACK 请求（含跨主进程交接期间拿锁前写入的有效请求）绝不删除、绝不标记已处理，保留给 _tick() 消费并回写 ACK；
        # 任何初始化异常立即回滚 owner 并释放字节锁。
        ttl_ns = max(_ACTIVE_REQ_TTL_NS, int((max(0.0, float(ack_timeout)) + 2.0) * 1_000_000_000))
        cutoff_ns = (
            acquire_started_ns if acquire_started_ns is not None else time.time_ns()
        ) - ttl_ns
        try:
            self._last = ""
            try:
                req_mtime_ns = self.request.stat().st_mtime_ns
            except OSError:
                req_mtime_ns = None
            if req_mtime_ns is not None and req_mtime_ns < cutoff_ns:
                try:
                    self._last = _sanitize_token(
                        _read_text_retry(self.request, encoding="ascii", cleanup_corrupt=True)
                    )
                    if self._last:
                        self._remember_handled(self._last)
                except (OSError, UnicodeDecodeError):
                    self._last = ""
            for req_file in self._list_req_files():
                try:
                    mtime_ns = req_file.stat().st_mtime_ns
                except OSError:
                    continue
                if mtime_ns >= cutoff_ns:
                    continue
                try:
                    raw = _read_text_retry(req_file, encoding="ascii", cleanup_corrupt=True)
                except (OSError, UnicodeDecodeError):
                    raw = ""
                tok = _sanitize_token(raw) or _sanitize_token(req_file.name[len(_REQ_PREFIX):])
                if tok:
                    self._remember_handled(tok)
                try:
                    req_file.unlink(missing_ok=True)
                except OSError:
                    pass
            self._owns_lock = True
            self._started_at = time.time()
            self.restore_status = status
            self.last_error = ""
            try:
                self.write_owner(hwnd=0)
            except OSError as exc:
                _log_state(f"写入 gui.owner.json 失败（降级继续）：{exc}")
        except BaseException:
            self.close()
            raise

    def write_owner(self, *, hwnd: int = 0) -> None:
        if not self._owns_lock:
            return
        payload = {
            "pid": os.getpid(),
            "hwnd": int(hwnd or 0),
            "exe": sys.executable,
            "started_at": self._started_at or time.time(),
        }
        _write_atomic_text(
            self.owner_path,
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )

    def update_hwnd(self, hwnd: int) -> None:
        if not self._owns_lock:
            return
        try:
            self.write_owner(hwnd=int(hwnd or 0))
        except OSError:
            pass

    def read_owner(self) -> dict | None:
        try:
            raw = _read_text_retry(self.owner_path, encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        if not raw.strip():
            return None
        try:
            data = json.loads(raw)
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def request_restore(self, token: str | None = None) -> str:
        tok = _sanitize_token(token or "") or uuid.uuid4().hex
        # 独立按 token 命名请求文件，彻底消除同一轮询周期内三开/多开单槽互相覆盖丢请求
        _write_atomic_text(self._req_path(tok), tok, encoding="ascii")
        return tok

    def _read_ack_tokens(self) -> list[str]:
        try:
            raw = _read_text_retry(self.ack_path, encoding="ascii", cleanup_corrupt=True)
        except (OSError, UnicodeDecodeError):
            return []
        tokens: list[str] = []
        for line in raw.splitlines():
            tok = _sanitize_token(line)
            if tok and tok not in tokens:
                tokens.append(tok)
        return tokens[-_ACK_RING_LIMIT:]

    def ack_restores(self, tokens: list[str] | tuple[str, ...]) -> bool:
        clean = [tok for tok in (_sanitize_token(t) for t in tokens) if tok]
        if not clean:
            return False
        existing = [t for t in self._read_ack_tokens() if t not in clean]
        existing.extend(clean)
        ring = existing[-_ACK_RING_LIMIT:]
        _write_atomic_text(self.ack_path, "\n".join(ring), encoding="ascii")
        clean_set = set(clean)
        if self._pending_ack_token in clean_set:
            self._pending_ack_token = ""
        if self._pending_ack_tokens:
            self._pending_ack_tokens = [t for t in self._pending_ack_tokens if t not in clean_set]
        return True

    def ack_restore(self, token: str | None = None) -> bool:
        if token is None:
            pending = list(self._pending_ack_tokens)
            if self._pending_ack_token and self._pending_ack_token not in pending:
                pending.append(self._pending_ack_token)
            if not pending:
                return False
            return self.ack_restores(pending)
        tok = _sanitize_token(token)
        if not tok:
            return False
        return self.ack_restores([tok])

    def _read_ack(self) -> str:
        tokens = self._read_ack_tokens()
        return tokens[-1] if tokens else ""

    def _has_ack(self, token: str) -> bool:
        tok = _sanitize_token(token)
        return bool(tok) and tok in self._read_ack_tokens()

    def _check_lease_permission_denied(self) -> bool:
        if self.lease.last_error == "permission_denied":
            self.restore_status = "permission_denied"
            self.last_error = str(self.lease.last_exception or "无法打开单实例锁文件（权限不足）")
            return True
        return False

    def acquire_or_restore(
        self,
        *,
        wait_ack: bool = True,
        ack_timeout: float = 1.8,
        ack_poll: float = 0.06,
    ) -> bool:
        self.last_error = ""
        acquire_started_ns = time.time_ns()
        if self.lease.acquire():
            self._on_acquired("acquired", acquire_started_ns=acquire_started_ns, ack_timeout=ack_timeout)
            return True

        owner = self.read_owner()
        self.owner_info = owner
        # 无论是否存在残留 gui.owner.json，只要锁文件本身为永久权限拒绝，一律明确回报 permission_denied
        if self._check_lease_permission_denied():
            return False

        old_pid = owner.get("pid") if isinstance(owner, dict) else None
        if isinstance(old_pid, int) and old_pid > 0 and old_pid != os.getpid():
            if _pid_alive(old_pid):
                _allow_set_foreground(old_pid)
            else:
                acquire_started_ns = time.time_ns()
                if self.lease.acquire():
                    self._on_acquired("reacquired", acquire_started_ns=acquire_started_ns, ack_timeout=ack_timeout)
                    return True
                if self._check_lease_permission_denied():
                    return False

        # 无端口/网络服务；主实例轮询独立请求文件。写失败如遇永久权限不足则明确区分返回。
        try:
            token = self.request_restore()
        except PermissionError as exc:
            if self.lease.last_error == "permission_denied":
                self.restore_status = "permission_denied"
                self.last_error = str(exc)
                return False
            raise

        if not wait_ack:
            self.restore_status = "requested"
            return False

        deadline = time.monotonic() + max(0.0, float(ack_timeout))
        poll = max(0.01, float(ack_poll))
        while True:
            if self._has_ack(token):
                self.restore_status = "restored"
                return False
            if isinstance(old_pid, int) and old_pid > 0 and old_pid != os.getpid():
                if not _pid_alive(old_pid):
                    acquire_started_ns = time.time_ns()
                    if self.lease.acquire(retries=2, retry_delay=0.05):
                        self._on_acquired("reacquired", acquire_started_ns=acquire_started_ns, ack_timeout=ack_timeout)
                        return True
                    if self._check_lease_permission_denied():
                        return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(poll, remaining))

        # 等待超时前再尝试一次：旧进程可能刚好在最后时刻退出并释放锁
        acquire_started_ns = time.time_ns()
        if self.lease.acquire(retries=0):
            self._on_acquired("reacquired", acquire_started_ns=acquire_started_ns, ack_timeout=ack_timeout)
            return True
        if self._check_lease_permission_denied():
            return False
        latest_owner = self.read_owner()
        if latest_owner is not None:
            self.owner_info = latest_owner
        self.restore_status = "timeout"
        return False

    def _read(self):
        return _read_text_retry(self.request, encoding="ascii", cleanup_corrupt=True)

    def peek_restore_tokens(self) -> list[str]:
        """扫描全部未处理的独立请求文件（及旧版 restore.request 兼容），不推进已处理状态。"""
        tokens: list[str] = []
        for req_file in self._list_req_files():
            raw = _read_text_retry(req_file, encoding="ascii", cleanup_corrupt=True)
            tok = _sanitize_token(raw)
            if tok:
                if tok not in self._handled_set and tok not in tokens:
                    tokens.append(tok)
        legacy = _sanitize_token(self._read())
        if legacy and legacy != self._last and legacy not in self._handled_set and legacy not in tokens:
            tokens.append(legacy)
        return tokens

    def peek_restore(self) -> str:
        """只读尚未处理的合法唤醒 token，不推进 _last（待窗口恢复成功后再确认）。"""
        tokens = self.peek_restore_tokens()
        return tokens[0] if tokens else ""

    def mark_restores_handled(self, tokens: list[str] | tuple[str, ...]) -> list[str]:
        handled: list[str] = []
        for raw in tokens:
            tok = _sanitize_token(raw)
            if not tok:
                continue
            self._last = tok
            self._remember_handled(tok)
            self._pending_ack_token = tok
            if tok not in self._pending_ack_tokens:
                self._pending_ack_tokens.append(tok)
            try:
                self._req_path(tok).unlink(missing_ok=True)
            except OSError:
                pass
            handled.append(tok)
        return handled

    def mark_restore_handled(self, token: str) -> None:
        self.mark_restores_handled([token])

    def consume_restore(self):
        tokens = self.peek_restore_tokens()
        if not tokens:
            return False
        self.mark_restores_handled(tokens)
        return True

    def close(self):
        if self._owns_lock:
            try:
                self.owner_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._owns_lock = False
        self.lease.release()
