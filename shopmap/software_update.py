"""Windows 正式版自更新。网络操作及进度回调均在调用线程运行。"""
from __future__ import annotations

import ctypes
from ctypes import wintypes as w
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import IncompleteRead
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import __version__ as CURRENT_VERSION
from . import ui_mode
from .settings import UPDATE_MIRROR


_REPO = "ggggoq/shopmap-updater"
_LATEST = f"https://api.github.com/repos/{_REPO}/releases/latest"
_DOWNLOAD = f"https://github.com/{_REPO}/releases/download"
_MANIFEST_NAME = "latest.json"
_LATEST_MANIFEST = f"https://github.com/{_REPO}/releases/latest/download/{_MANIFEST_NAME}"
_CDNS = {"release-assets.githubusercontent.com", "objects.githubusercontent.com",
         "github-releases.githubusercontent.com"}
_LIGHT = "OneClickDistributor.exe"
_SETUP = "OneClickDistributorSetup.exe"
_MAIN = "一键分发工具.exe"
_HELPER_EXE = "updater-helper.exe"
_JOB_FILE = "update-job.json"
_API_CACHE_FILE = "shopmap-update-api-cache.json"
_STAGED_FILES = (_LIGHT, _SETUP, _HELPER_EXE, _JOB_FILE)
_PART = r"(?:0|[1-9][0-9]*)"
_VERSION = re.compile(rf"({_PART})\.({_PART})\.({_PART})")
_TAG_MANIFEST_RE = re.compile(
    rf"^https://github\.com/{re.escape(_REPO)}/releases/download/v?{_PART}\.{_PART}\.{_PART}/{re.escape(_MANIFEST_NAME)}$"
)
_RELEASES_PAGE = f"https://github.com/{_REPO}/releases/latest"
_PREFIX = "shopmap-update-"
_BLOCK = 1024 * 1024
_NOTICE = "SHOPMAP_UPDATED_VERSION"
_NOTICE_EXE = "SHOPMAP_UPDATED_EXE"
_CLEANUP_DIR = "SHOPMAP_UPDATE_CLEANUP"
_MUTEX_PREFIX = "Local\\ShopmapUpdate-"


@dataclass(frozen=True)
class Release:
    version: str
    notes: str
    name: str
    url: str
    size: int
    sha256: str


def _newer(version: str) -> bool:
    match = _VERSION.fullmatch(version)
    return bool(match and tuple(map(int, match.groups())) >
                tuple(map(int, CURRENT_VERSION.split("."))))


def _validate_mirror_url(raw_base: str) -> str:
    base = str(raw_base).strip().rstrip("/")
    parts = urlsplit(base)
    if (parts.scheme != "https" or not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]+)?", parts.netloc)
            or not re.fullmatch(r"(?:/[A-Za-z0-9._~-]+)*", parts.path)
            or any(seg in (".", "..") for seg in parts.path.split("/"))
            or parts.query or parts.fragment or not base.startswith("https://")):
        raise ValueError("国内更新地址须为管理员指定的 HTTPS 目录，不能含账号、查询参数或相对路径。")
    return base


def _mirror_bases() -> list[str]:
    if not UPDATE_MIRROR or _office_share() is not None:
        return []
    raw_items = [seg.strip() for seg in re.split(r"[,;\s]+", str(UPDATE_MIRROR)) if seg.strip()]
    out: list[str] = []
    for item in raw_items:
        base = _validate_mirror_url(item)
        if base not in out:
            out.append(base)
    return out


def _mirror_base() -> str:
    bases = _mirror_bases()
    return bases[0] if bases else ""


def _office_share() -> Path | None:
    """Windows 文件共享走员工当前的访问权限，不接受清单提供的共享路径。"""
    raw = str(UPDATE_MIRROR)
    if not raw.startswith("\\\\"):
        return None
    parts = raw[2:].rstrip("\\").split("\\")
    if (len(parts) < 2 or not re.fullmatch(r"[\w.-]+", parts[0]) or parts[0] in (".", "..")
            or any(not part or part.endswith((".", " ")) or re.search(r'[/:*?"<>|\x00-\x1f]', part)
                   for part in parts[1:]) or parts[1].endswith("$")):
        raise ValueError(r"办公室更新地址须为普通共享文件夹，例如 \\文件服务器\软件更新。")
    return Path(raw)


def _validate(release: Release) -> None:
    if not _newer(release.version):
        raise ValueError("只能更新到更高的三段稳定版本。")
    if release.name not in (_LIGHT, _SETUP) or release.url not in {
        f"{_DOWNLOAD}/{prefix}{release.version}/{release.name}" for prefix in ("", "v")
    }:
        raise ValueError("更新附件不属于官方仓库或版本。")
    if (type(release.size) is not int or release.size <= 0
            or not isinstance(release.sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", release.sha256)):
        raise ValueError("GitHub 缺少有效的附件大小或 SHA-256。")


class _Redirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if "\\" in newurl or target.fragment or target.scheme != "https":
            raise ValueError("拒绝非官方更新重定向。")
        if req.full_url == _LATEST_MANIFEST and _TAG_MANIFEST_RE.fullmatch(newurl):
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        if (req.full_url == _LATEST
                or any(req.full_url.startswith(m + "/") for m in _mirror_bases())
                or target.netloc.lower() not in _CDNS):
            raise ValueError("拒绝非官方更新重定向。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, offset: int = 0, extra_headers: dict[str, str] | None = None):
    headers = {"User-Agent": f"shopmap-updater/{CURRENT_VERSION}",
               "Accept-Encoding": "identity"}
    if url == _LATEST:
        headers.update({"Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28"})
    elif offset:
        headers["Range"] = f"bytes={offset}-"
    if extra_headers:
        headers.update(extra_headers)
    timeout = 30 if url in (_LATEST, _LATEST_MANIFEST) else 60
    return build_opener(_Redirects()).open(Request(url, headers=headers), timeout=timeout)


def _api_cache_path() -> Path:
    return Path(tempfile.gettempdir()) / _API_CACHE_FILE


def _read_api_cache() -> tuple[str, bytes]:
    try:
        path = _api_cache_path()
        if not path.is_file():
            return "", b""
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("url") != _LATEST:
            return "", b""
        etag = str(data.get("etag") or "").strip()
        raw_text = data.get("body")
        if etag and isinstance(raw_text, str) and raw_text:
            raw = raw_text.encode("utf-8")
            if len(raw) <= _BLOCK:
                return etag, raw
    except Exception:
        pass
    return "", b""


def _write_api_cache(etag: str, raw: bytes) -> None:
    if not etag or not raw or len(raw) > _BLOCK:
        return
    try:
        payload = {"url": _LATEST, "etag": etag.strip(), "body": raw.decode("utf-8")}
        _api_cache_path().write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _is_rate_limited(exc: HTTPError) -> bool:
    if exc.code == 429:
        return True
    if exc.code != 403:
        return False
    hdrs = exc.headers
    if hdrs is not None and str(hdrs.get("X-RateLimit-Remaining", "")).strip() == "0":
        return True
    reason = str(getattr(exc, "reason", "") or "").lower()
    if "rate limit" in reason or "too many" in reason:
        return True
    return False


def _rate_limit_wait_hint(exc: HTTPError) -> str:
    hdrs = exc.headers
    if hdrs is None:
        return "请稍后再试；"
    retry_after = str(hdrs.get("Retry-After", "")).strip()
    if retry_after.isdigit():
        mins = max(1, (int(retry_after) + 59) // 60)
        return f"预计约 {mins} 分钟后恢复；"
    reset = str(hdrs.get("X-RateLimit-Reset", "")).strip()
    if reset.isdigit():
        delta = int(reset) - int(time.time())
        if 0 < delta <= 7200:
            mins = max(1, (delta + 59) // 60)
            return f"预计约 {mins} 分钟后自动恢复；"
    return "请稍后再试；"


def _format_http_error(exc: HTTPError, stage: str) -> ValueError:
    if _is_rate_limited(exc):
        wait_hint = _rate_limit_wait_hint(exc)
        return ValueError(
            f"{stage}时遇到访问限流（HTTP {exc.code}），{wait_hint}"
            f"原版本仍可正常使用，也可手动下载覆盖 {_MAIN}。"
        )
    if exc.code == 403:
        return ValueError(f"{stage}被服务器拒绝（HTTP 403），原版本仍可使用，请稍后重试或手动覆盖更新。")
    return ValueError(f"{stage}失败（HTTP {exc.code}），原版本仍可使用，请稍后重试。")


class _TransferUnavailable(ValueError):
    pass


def _retry_transfer(operation, stage):
    for attempt in range(3):
        try:
            return operation()
        except HTTPError as exc:
            if exc.code not in (408, 500, 502, 503, 504):
                raise
            exc.close()
            cause = exc
        except (URLError, TimeoutError, ConnectionError, IncompleteRead) as exc:
            cause = exc.reason if isinstance(exc, URLError) else exc
            if not isinstance(cause, (TimeoutError, ConnectionError, IncompleteRead)):
                raise
        if attempt == 2:
            raise _TransferUnavailable(f"{stage}时连接超时或中断，已尝试 3 次。原版本仍可使用；"
                             "请稍后重试，或用浏览器下载完整安装包。") from cause
        time.sleep(attempt + 1)


def _fetch_api_latest_with_etag() -> bytes | None:
    """回退访问 GitHub API 时启用 ETag 条件请求（304 不计入 60/h 匿名限额）。"""
    etag, cached = _read_api_cache()
    try:
        resp_cm = _open(_LATEST, extra_headers={"If-None-Match": etag}) if etag else _open(_LATEST)
        with resp_cm as response:
            raw = response.read(_BLOCK + 1)
            headers = getattr(response, "headers", None)
            new_etag = str(headers.get("ETag") or "").strip() if headers is not None else ""
            if new_etag and len(raw) <= _BLOCK:
                _write_api_cache(new_etag, raw)
            return raw
    except HTTPError as exc:
        if exc.code == 304 and cached:
            exc.close()
            return cached
        if exc.code == 404:
            exc.close()
            return None
        raise


def check_update() -> Release | None:
    """无更新返回 None；网络故障或新版附件不完整则抛出异常。"""
    def read_metadata(url, stage):
        def read():
            with _open(url) as response:
                return response.read(_BLOCK + 1)
        return _retry_transfer(read, stage)

    def read_github_metadata():
        # 优先走不计入 api.github.com 60/h 限额的官方 Release 清单直链；
        # 仅在旧版本缺少 latest.json(404) 或直链返回 HTTP 错误时回退到带 ETag 的 API。
        try:
            with _open(_LATEST_MANIFEST) as response:
                return response.read(_BLOCK + 1)
        except HTTPError as manifest_err:
            manifest_err.close()
        return _fetch_api_latest_with_etag()

    share = _office_share()
    mirrors = _mirror_bases()
    raw = None
    if share is not None:
        try:
            with (share / _MANIFEST_NAME).open("rb") as f:
                raw = f.read(_BLOCK + 1)
        except OSError as exc:
            raise ValueError(f"读不到办公室更新清单，请确认已连办公网络且可访问：{share}") from exc
    elif mirrors:
        for base in mirrors:
            try:
                raw = read_metadata(f"{base}/{_MANIFEST_NAME}", "获取国内更新信息")
                break
            except (HTTPError, URLError, _TransferUnavailable) as exc:
                if isinstance(exc, HTTPError):
                    exc.close()
    if raw is None:
        try:
            raw = _retry_transfer(read_github_metadata, "获取 GitHub 版本信息")
        except HTTPError as exc:
            err = _format_http_error(exc, "获取 GitHub 版本信息")
            exc.close()
            raise err from None
        if raw is None:
            return None
    if len(raw) > _BLOCK:
        raise ValueError("更新清单过大。")
    data = json.loads(raw)
    if data.get("draft") is not False or data.get("prerelease") is not False:
        return None
    tag = data.get("tag_name", "")
    version = tag.removeprefix("v")
    if not _newer(version):
        return None
    notes = (data.get("body") or "").strip()
    if len(notes) > 500:
        notes = notes[:499].rstrip() + "…"
    for name in (_LIGHT, _SETUP):
        for asset in data.get("assets", []):
            if asset.get("name") != name or asset.get("state") != "uploaded":
                continue
            url = asset.get("browser_download_url")
            if url != f"{_DOWNLOAD}/{tag}/{name}":
                raise ValueError("GitHub 附件地址与发布标签不符。")
            digest = asset.get("digest") or ""
            if not digest.startswith("sha256:"):
                raise ValueError("GitHub 未提供附件的 SHA-256。")
            release = Release(version, notes, name, url, asset.get("size"),
                              digest[7:].lower())
            _validate(release)
            return release
    raise ValueError("新版本尚无可用的官方 Windows 附件。")


def download_update(release: Release, progress: Callable[[int], None]) -> Path:
    """下载到独立目录。100 表示校验通过；放弃已下载更新时可调用 discard_download。"""
    _validate(release)
    if getattr(sys, "frozen", False):
        _installed_target(release)  # 不为不受支持的安装布局下载大型离线包。
    directory = Path(tempfile.mkdtemp(prefix=_PREFIX)).resolve()
    path = directory / release.name
    try:
        progress(0)
        digest = hashlib.sha256()
        last = 0
        with path.open("xb") as output:
            url = release.url
            share = _office_share()

            def reset_output():
                nonlocal digest, last
                if output.tell():
                    output.seek(0)
                    output.truncate()
                digest = hashlib.sha256()
                last = 0
                progress(0)

            def receive():
                nonlocal digest, last
                offset = output.tell()
                if share is not None:
                    # _validate 已锁定为受支持的数字版本和两个固定文件名。
                    tag = release.url.rsplit("/", 2)[1]
                    try:
                        source = (share / tag / release.name).open("rb")
                    except OSError as exc:
                        raise ValueError(f"无法读取办公室更新包：{share / tag / release.name}") from exc
                else:
                    source = _open(url, offset) if 0 < offset < release.size else _open(url)
                with source as response:
                    if share is not None:
                        response.seek(offset)
                    elif getattr(response, "status", 200) == 206:
                        expected = f"bytes {offset}-{release.size - 1}/{release.size}"
                        if response.headers.get("Content-Range") != expected:
                            raise ValueError("更新服务器返回的续传范围不正确，请重新下载。")
                    elif offset:
                        # CDN 忽略 Range 时返回整个文件，不得拼在旧内容后。
                        reset_output()
                    while chunk := response.read(_BLOCK):
                        if output.tell() + len(chunk) > release.size:
                            raise ValueError("下载内容超出 GitHub 标记的大小。")
                        output.write(chunk)
                        digest.update(chunk)
                        percent = min(99, output.tell() * 100 // release.size)
                        if percent != last:
                            progress(percent)
                            last = percent
                    if output.tell() < release.size:
                        raise IncompleteRead(b"", release.size - output.tell())

            if share is not None:
                _retry_transfer(receive, "从办公室共享文件夹复制更新包")
            else:
                rel_suffix = release.url[len(_DOWNLOAD):]
                # 从已验证的 GitHub URL 提取 tag/name，不接受清单指定的第三方跳转。
                candidates = [(m + rel_suffix, "从国内地址下载更新包") for m in _mirror_bases()]
                candidates.append((release.url, "下载更新包"))
                for idx, (cand_url, stage) in enumerate(candidates):
                    url = cand_url
                    try:
                        _retry_transfer(receive, stage)
                        break
                    except (HTTPError, URLError, _TransferUnavailable) as exc:
                        is_last = idx == len(candidates) - 1
                        if not is_last:
                            if isinstance(exc, HTTPError):
                                exc.close()
                            reset_output()
                            continue
                        if isinstance(exc, HTTPError):
                            err = _format_http_error(exc, stage)
                            exc.close()
                            raise err from None
                        raise
        if digest.hexdigest() != release.sha256:
            raise ValueError("下载不完整或 SHA-256 不符。")
        progress(100)
        return path
    except BaseException:
        path.unlink(missing_ok=True)
        directory.rmdir()
        raise


def _staged_dir(directory: Path) -> bool:
    return (directory.is_absolute() and directory == directory.resolve()
            and directory.parent == Path(tempfile.gettempdir()).resolve()
            and directory.name.startswith(_PREFIX))


def _staged(path: Path) -> bool:
    return (path.is_absolute() and path == path.resolve()
            and _staged_dir(path.parent) and path.name in (_LIGHT, _SETUP))


def _staged_job(path: Path) -> bool:
    return (path.is_absolute() and path == path.resolve()
            and _staged_dir(path.parent) and path.name == _JOB_FILE)


def _cleanup_staged_dir(directory: Path, *, ignore_locked: bool = True) -> None:
    """仅移除本模块临时目录里已知的更新文件与空目录，不递归删除。"""
    try:
        resolved = directory.resolve()
    except OSError:
        return
    if not _staged_dir(resolved) or not resolved.exists():
        return
    for name in _STAGED_FILES:
        target = resolved / name
        if not target.exists():
            continue
        for attempt in range(5):
            try:
                target.unlink(missing_ok=True)
                break
            except PermissionError:
                if not ignore_locked or attempt == 4:
                    if not ignore_locked:
                        raise
                    break
                time.sleep(0.1)
    try:
        resolved.rmdir()
    except OSError:
        if not ignore_locked:
            raise


def discard_download(path: Path) -> None:
    """仅移除本模块临时目录里的附件及相关作业文件，不递归删除。"""
    if not _staged(path):
        raise ValueError("不是更新下载目录。")
    for name in (path.name, _JOB_FILE, _HELPER_EXE):
        (path.parent / name).unlink(missing_ok=True)
    if path.parent.exists():
        path.parent.rmdir()


def consume_update_notice() -> str | None:
    """新 Tk 主窗口就绪时调用一次；只有实际运行了预期路径和版本才提示。"""
    cleanup_dir = os.environ.pop(_CLEANUP_DIR, None)
    if cleanup_dir:
        try:
            _cleanup_staged_dir(Path(cleanup_dir), ignore_locked=True)
        except OSError:
            pass
    version = os.environ.pop(_NOTICE, None)
    exe = os.environ.pop(_NOTICE_EXE, None)
    if (getattr(sys, "frozen", False) and version == CURRENT_VERSION and exe
            and Path(exe) == Path(sys.executable).resolve()):
        return version
    return None


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", w.DWORD), ("dwHighDateTime", w.DWORD)]

    def as_int(self) -> int:
        return (int(self.dwHighDateTime) << 32) | int(self.dwLowDateTime)


def _kernel32():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    def api(name, restype, *argtypes):
        fn = getattr(kernel, name)
        fn.restype = restype
        fn.argtypes = argtypes

    api("OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
    api("CloseHandle", w.BOOL, w.HANDLE)
    api("QueryFullProcessImageNameW", w.BOOL, w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD))
    api("GetProcessTimes", w.BOOL, w.HANDLE, ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME))
    api("WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
    api("CreateMutexW", w.HANDLE, w.LPVOID, w.BOOL, w.LPCWSTR)
    api("ReleaseMutex", w.BOOL, w.HANDLE)
    api("GetExitCodeProcess", w.BOOL, w.HANDLE, ctypes.POINTER(w.DWORD))
    api("K32EnumProcesses", w.BOOL, ctypes.POINTER(w.DWORD), w.DWORD, ctypes.POINTER(w.DWORD))
    api("ReplaceFileW", w.BOOL, w.LPCWSTR, w.LPCWSTR, w.LPCWSTR, w.DWORD, w.LPVOID, w.LPVOID)
    return kernel


def _process_identity(kernel, handle) -> tuple[Path, int]:
    buffer = ctypes.create_unicode_buffer(32768)
    length = w.DWORD(len(buffer))
    if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(length)):
        raise ctypes.WinError(ctypes.get_last_error())
    created, exited, kernel_t, user_t = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
    if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                  ctypes.byref(kernel_t), ctypes.byref(user_t)):
        raise ctypes.WinError(ctypes.get_last_error())
    return Path(buffer.value).resolve(), created.as_int()


def _collect_wait_pids(exe: Path) -> list[dict[str, int]]:
    """收集当前单文件父子进程 PID 与创建时间，供原生更新器校验后等待退出。"""
    kernel = _kernel32()
    entries: list[dict[str, int]] = []
    seen: set[int] = set()
    for pid in (os.getpid(), os.getppid()):
        if not pid or pid in seen:
            continue
        seen.add(pid)
        handle = kernel.OpenProcess(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            image, created = _process_identity(kernel, handle)
            if image != exe:
                raise ValueError("无法确认单文件程序的启动进程，请关闭程序后手动更新。")
            entries.append({"pid": int(pid), "creationTime": created})
        finally:
            kernel.CloseHandle(handle)
    return entries


def _wait_for_pids(wait_pids: list[dict[str, int]], exe: Path, timeout_sec: float = 120.0) -> None:
    """校验旧进程映像路径与创建时间匹配后再等待其自然退出，绝不强杀。"""
    if os.name != "nt" or not wait_pids:
        return
    kernel = _kernel32()
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    for item in wait_pids:
        pid = int(item["pid"])
        expected_created = int(item["creationTime"])
        handle = kernel.OpenProcess(0x00100000 | 0x1000, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            if err in (5, 87):  # ERROR_ACCESS_DENIED (PID 复用) 或 ERROR_INVALID_PARAMETER (已退出)
                continue
            raise ctypes.WinError(err)
        try:
            try:
                image, created = _process_identity(kernel, handle)
            except OSError:
                continue
            if image != exe or created != expected_created:
                continue
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            result = kernel.WaitForSingleObject(handle, remaining_ms)
            if result == 0x102:  # WAIT_TIMEOUT
                raise RuntimeError("旧程序未完全退出，更新已取消。")
            if result != 0:
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(handle)


def _ensure_no_running_instance(exe: Path) -> None:
    """用 K32EnumProcesses 确认同一安装路径下没有其他仍在运行的程序实例。"""
    if os.name != "nt":
        return
    kernel = _kernel32()
    capacity = 4096
    while True:
        buf = (w.DWORD * capacity)()
        needed = w.DWORD(0)
        if not kernel.K32EnumProcesses(buf, ctypes.sizeof(buf), ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        count = needed.value // ctypes.sizeof(w.DWORD)
        if count < capacity or capacity >= 65536:
            break
        capacity *= 2
    current_pid = os.getpid()
    for i in range(count):
        pid = int(buf[i])
        if pid <= 0 or pid == current_pid:
            continue
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            continue
        try:
            exit_code = w.DWORD(0)
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                continue
            if exit_code.value != 259:  # STILL_ACTIVE
                continue
            image_buf = ctypes.create_unicode_buffer(32768)
            length = w.DWORD(len(image_buf))
            if not kernel.QueryFullProcessImageNameW(handle, 0, image_buf, ctypes.byref(length)):
                continue
            if Path(image_buf.value).resolve() == exe:
                raise RuntimeError("同一安装目录仍有程序运行，请关闭其他窗口后重试。")
        finally:
            kernel.CloseHandle(handle)


@contextmanager
def _acquire_update_mutex(name: str):
    if os.name != "nt":
        yield
        return
    kernel = _kernel32()
    handle = kernel.CreateMutexW(None, False, name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    owns = False
    try:
        wait = kernel.WaitForSingleObject(handle, 0)
        if wait in (0, 0x80):  # WAIT_OBJECT_0 or WAIT_ABANDONED
            owns = True
        elif wait == 0x102:  # WAIT_TIMEOUT
            raise RuntimeError("另一个更新正在进行。")
        else:
            raise ctypes.WinError(ctypes.get_last_error())
        yield
    finally:
        if owns:
            kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)


_REPLACE_RETRY_ERRORS = frozenset({5, 32, 1175, 1176})


def _replace_file(target: Path, replacement: Path, backup: Path,
                  *, max_attempts: int = 15, retry_delay: float = 0.2) -> None:
    if os.name == "nt":
        kernel = _kernel32()
        for attempt in range(max_attempts):
            # REPLACEFILE_IGNORE_MERGE_ERRORS = 0x2
            if kernel.ReplaceFileW(str(target), str(replacement), str(backup), 0x2, None, None):
                return
            err = ctypes.get_last_error()
            if err not in _REPLACE_RETRY_ERRORS or attempt + 1 >= max_attempts:
                raise ctypes.WinError(err)
            time.sleep(retry_delay)
    else:
        shutil.copy2(target, backup)
        os.replace(replacement, target)


def _clean_pyinstaller_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("_PYI_") and k != "_MEIPASS2"}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    if extra:
        env.update(extra)
    return env


def _start_detached(cmd: list[str], *, cwd: Path, env: dict[str, str], creationflags: int = 0) -> subprocess.Popen:
    return subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creationflags,
    )


def _show_update_error(message: str) -> None:
    if os.name != "nt" or os.environ.get("SHOPMAP_UPDATE_NO_POPUP") == "1" or ui_mode.is_headless():
        return
    try:
        ctypes.windll.user32.MessageBoxW(None, message, "一键分发工具 · 更新未完成", 0x10)
    except Exception:
        pass


def _validate_job(job: dict, job_file: Path):
    if not isinstance(job, dict):
        raise ValueError("更新任务文件格式不正确。")
    asset = Path(str(job.get("asset", ""))).resolve(strict=True)
    if not _staged(asset) or asset.parent != job_file.parent:
        raise ValueError("更新附件路径不正确。")
    setup = bool(job.get("setup", False))
    if setup != (asset.name == _SETUP):
        raise ValueError("更新模式与附件类型不匹配。")
    exe = Path(str(job.get("exe", ""))).resolve(strict=True)
    allowed = (_MAIN,) if setup else (_MAIN, _LIGHT)
    if exe.name not in allowed or exe.parent == exe.parent.parent:
        raise ValueError("目标程序路径不支持自动更新。")
    size = job.get("size")
    sha256 = job.get("sha256")
    version = str(job.get("version", ""))
    mutex = str(job.get("mutex", ""))
    old_size = job.get("oldSize")
    old_time = job.get("oldTime")
    wait_pids = job.get("waitPids", [])
    if (type(size) is not int or size <= 0
            or not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256)
            or not _VERSION.fullmatch(version)
            or not mutex.startswith(_MUTEX_PREFIX)
            or type(old_size) is not int or old_size < 0
            or type(old_time) is not int
            or not isinstance(wait_pids, list)):
        raise ValueError("更新任务参数校验失败。")
    normalized_pids: list[dict[str, int]] = []
    for item in wait_pids:
        if not isinstance(item, dict) or type(item.get("pid")) is not int or type(item.get("creationTime")) is not int:
            raise ValueError("更新等待进程信息格式不正确。")
        normalized_pids.append({"pid": item["pid"], "creationTime": item["creationTime"]})
    return exe, asset, setup, size, sha256, version, mutex, old_size, old_time, normalized_pids


def apply_update_job(job_path: str | Path, *, wait_timeout: float = 120.0) -> None:
    """由独立更新进程（--apply-update <job_file>）执行：等旧进程退出、验哈希、原子替换并重启。"""
    job_file = Path(job_path).resolve(strict=True)
    if not _staged_job(job_file):
        raise ValueError("不是有效的更新任务文件。")
    work = job_file.parent
    raw = json.loads(job_file.read_text(encoding="utf-8"))
    exe, asset, setup, size, sha256, version, mutex, old_size, old_time, wait_pids = _validate_job(raw, job_file)
    dir_path = exe.parent
    stage: Path | None = None
    backup: Path | None = None
    current_exe = Path(sys.executable).resolve() if getattr(sys, "frozen", False) else None
    try:
        _wait_for_pids(wait_pids, exe, timeout_sec=wait_timeout)
        with _acquire_update_mutex(mutex):
            old = exe.stat()
            if old.st_size != old_size or old.st_mtime_ns != old_time:
                raise RuntimeError("原程序文件已改变，请重新检查版本。")
            _ensure_no_running_instance(exe)
            child_env = _clean_pyinstaller_env({
                _NOTICE: version,
                _NOTICE_EXE: str(exe),
                _CLEANUP_DIR: str(work),
            })
            with asset.open("rb") as source:
                digest = hashlib.sha256()
                total = 0
                while chunk := source.read(_BLOCK):
                    total += len(chunk)
                    digest.update(chunk)
                if total != size or digest.hexdigest() != sha256:
                    raise RuntimeError("更新附件复核失败。")
                if not setup:
                    stage = dir_path / f"{uuid.uuid4().hex}.tmp"
                    backup = dir_path / f"{stage.name}.bak"
                    with stage.open("xb") as output:
                        source.seek(0)
                        while chunk := source.read(_BLOCK):
                            output.write(chunk)
                        output.flush()
                        os.fsync(output.fileno())
            if setup:
                flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                proc = subprocess.run(
                    [str(asset), "--update-dir", str(dir_path)],
                    cwd=str(work),
                    env=child_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    creationflags=flags,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"安装器退出码：{proc.returncode}")
            else:
                assert stage is not None and backup is not None
                _replace_file(exe, stage, backup)
                try:
                    _start_detached([str(exe)], cwd=dir_path, env=child_env)
                except Exception:
                    _replace_file(exe, backup, stage)
                    raise
                backup.unlink(missing_ok=True)
    finally:
        if stage is not None:
            stage.unlink(missing_ok=True)
        job_file.unlink(missing_ok=True)
        for name in (asset.name, _HELPER_EXE):
            candidate = work / name
            if not candidate.exists():
                continue
            try:
                candidate.unlink(missing_ok=True)
            except PermissionError:
                # 冻结单文件更新器无法在退出前删除自身，已通过 SHOPMAP_UPDATE_CLEANUP 交由重启后的新程序清理。
                if current_exe is None or candidate.resolve() != current_exe:
                    raise
        try:
            work.rmdir()
        except OSError:
            if current_exe is None or current_exe.parent != work:
                pass


def apply_update_cli(job_path: str) -> int:
    """命令行 --apply-update 入口；失败时用 Win32 原生 MessageBoxW 提示并返回 1。"""
    try:
        apply_update_job(job_path)
        return 0
    except Exception as exc:  # noqa: BLE001
        _show_update_error(str(exc) or f"{type(exc).__name__}")
        return 1


def _installed_target(release: Release) -> Path:
    if os.name != "nt" or not getattr(sys, "frozen", False):
        raise ValueError("自动安装仅支持 Windows 正式单文件版。")
    exe = Path(sys.executable).resolve(strict=True)
    allowed = (_MAIN, _LIGHT) if release.name == _LIGHT else (_MAIN,)
    if exe.name not in allowed or exe.parent == exe.parent.parent:
        raise ValueError("当前程序名或安装目录不支持自动更新。")
    if release.name == _SETUP:
        local = os.environ.get("LOCALAPPDATA")
        default = local and exe.parent == (Path(local) / "一键分发工具").resolve()
        runtime = exe.parent / "multi-platform-auto-upload" / "runtime" / "python.exe"
        if not default and not (runtime.is_file() and (exe.parent / "bin").is_dir()):
            raise ValueError("不在完整安装目录中，请手动运行完整安装包。")
    return exe


def launch_update(release: Release, path: Path) -> None:
    """用户同意且业务空闲后调用；成功返回即应退出 Tk/进程。失败时保留旧进程。"""
    if not _staged(path) or path.name != release.name:
        raise ValueError("更新附件路径不正确。")
    try:
        _validate(release)
        if path.stat().st_size != release.size:
            raise ValueError("更新附件大小已改变。")
        exe = _installed_target(release)
        old = exe.stat()
        mutex = _MUTEX_PREFIX + hashlib.sha256(os.path.normcase(str(exe)).encode()).hexdigest()
        wait_pids = _collect_wait_pids(exe)
        is_setup = release.name == _SETUP
        if is_setup:
            runner = path.parent / _HELPER_EXE
            shutil.copyfile(exe, runner)
        else:
            runner = path
        job = dict(
            exe=str(exe),
            asset=str(path),
            waitPids=wait_pids,
            size=release.size,
            sha256=release.sha256,
            version=release.version,
            setup=is_setup,
            mutex=mutex,
            oldSize=old.st_size,
            oldTime=old.st_mtime_ns,
        )
        job_file = path.parent / _JOB_FILE
        job_file.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
        env = _clean_pyinstaller_env()
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        _start_detached(
            [str(runner), "--apply-update", str(job_file)],
            cwd=Path(tempfile.gettempdir()).resolve(),
            env=env,
            creationflags=flags,
        )
    except BaseException:
        discard_download(path)
        raise
