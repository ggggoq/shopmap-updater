"""Windows 正式版自更新。网络操作及进度回调均在调用线程运行。"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from http.client import IncompleteRead
from base64 import b64encode
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import __version__ as CURRENT_VERSION
from .settings import UPDATE_MIRROR


_REPO = "ggggoq/shopmap-updater"
_LATEST = f"https://api.github.com/repos/{_REPO}/releases/latest"
_DOWNLOAD = f"https://github.com/{_REPO}/releases/download"
_CDNS = {"release-assets.githubusercontent.com", "objects.githubusercontent.com",
         "github-releases.githubusercontent.com"}
_LIGHT = "OneClickDistributor.exe"
_SETUP = "OneClickDistributorSetup.exe"
_MAIN = "一键分发工具.exe"
_PART = r"(?:0|[1-9][0-9]*)"
_VERSION = re.compile(rf"({_PART})\.({_PART})\.({_PART})")
_PREFIX = "shopmap-update-"
_BLOCK = 1024 * 1024
_NOTICE = "SHOPMAP_UPDATED_VERSION"
_NOTICE_EXE = "SHOPMAP_UPDATED_EXE"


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


def _mirror_base() -> str:
    if not UPDATE_MIRROR or _office_share() is not None:
        return ""
    base = str(UPDATE_MIRROR).rstrip("/")
    parts = urlsplit(base)
    if (parts.scheme != "https" or not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]+)?", parts.netloc)
            or not re.fullmatch(r"(?:/[A-Za-z0-9._~-]+)*", parts.path)
            or any(seg in (".", "..") for seg in parts.path.split("/"))
            or parts.query or parts.fragment or not base.startswith("https://")):
        raise ValueError("国内更新地址须为管理员指定的 HTTPS 目录，不能含账号、查询参数或相对路径。")
    return base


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
        if (req.full_url == _LATEST or (_mirror_base() and req.full_url.startswith(_mirror_base() + "/"))
                or target.scheme != "https"
                or target.netloc.lower() not in _CDNS
                or "\\" in newurl or target.fragment):
            raise ValueError("拒绝非官方更新重定向。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, offset: int = 0):
    headers = {"User-Agent": f"shopmap-updater/{CURRENT_VERSION}",
               "Accept-Encoding": "identity"}
    if url == _LATEST:
        headers.update({"Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28"})
    elif offset:
        headers["Range"] = f"bytes={offset}-"
    return build_opener(_Redirects()).open(Request(url, headers=headers), timeout=30 if url == _LATEST else 60)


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


def check_update() -> Release | None:
    """无更新返回 None；网络故障或新版附件不完整则抛出异常。"""
    def read_metadata(url, stage):
        def read():
            with _open(url) as response:
                return response.read(_BLOCK + 1)
        return _retry_transfer(read, stage)

    share = _office_share()
    mirror = _mirror_base()
    raw = None
    if share is not None:
        try:
            with (share / "latest.json").open("rb") as f:
                raw = f.read(_BLOCK + 1)
        except OSError as exc:
            raise ValueError(f"读不到办公室更新清单，请确认已连办公网络且可访问：{share}") from exc
    elif mirror:
        try:
            raw = read_metadata(mirror + "/latest.json", "获取国内更新信息")
        except (URLError, _TransferUnavailable) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
    if raw is None:
        try:
            raw = read_metadata(_LATEST, "获取 GitHub 版本信息")
        except HTTPError as exc:
            if exc.code != 404:
                raise
            exc.close()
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
                        output.seek(0)
                        output.truncate()
                        digest = hashlib.sha256()
                        last = 0
                        progress(0)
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

            mirror = _mirror_base()
            if share is not None:
                _retry_transfer(receive, "从办公室共享文件夹复制更新包")
            elif mirror:
                # 从已验证的 GitHub URL 提取 tag/name，不接受清单指定的第三方跳转。
                url = mirror + release.url[len(_DOWNLOAD):]
                try:
                    _retry_transfer(receive, "从国内地址下载更新包")
                except (URLError, _TransferUnavailable) as exc:
                    if isinstance(exc, HTTPError):
                        exc.close()
                    url = release.url
            if share is None and url == release.url:
                _retry_transfer(receive, "下载更新包")
        if digest.hexdigest() != release.sha256:
            raise ValueError("下载不完整或 SHA-256 不符。")
        progress(100)
        return path
    except BaseException:
        path.unlink(missing_ok=True)
        directory.rmdir()
        raise


def _staged(path: Path) -> bool:
    return (path.is_absolute() and path == path.resolve()
            and path.parent.parent == Path(tempfile.gettempdir()).resolve()
            and path.parent.name.startswith(_PREFIX) and path.name in (_LIGHT, _SETUP))


def discard_download(path: Path) -> None:
    """仅移除本模块临时目录里的附件，不递归删除。"""
    if not _staged(path):
        raise ValueError("不是更新下载目录。")
    path.unlink(missing_ok=True)
    if path.parent.exists():
        path.parent.rmdir()


def consume_update_notice() -> str | None:
    """新 Tk 主窗口就绪时调用一次；只有实际运行了预期路径和版本才提示。"""
    version = os.environ.pop(_NOTICE, None)
    exe = os.environ.pop(_NOTICE_EXE, None)
    if (getattr(sys, "frozen", False) and version == CURRENT_VERSION and exe
            and Path(exe) == Path(sys.executable).resolve()):
        return version
    return None


def _wait_handles(stack: ExitStack, exe: Path) -> list[int]:
    """在父子仍活着时打开内核句柄；辅助进程继承它们，不按可能复用的 PID 等待。"""
    from ctypes import wintypes as w

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR,
                                                  ctypes.POINTER(w.DWORD)]
    handles = []
    for pid in (os.getpid(), os.getppid()):
        handle = kernel.OpenProcess(0x00100000 | 0x1000, True, pid)  # SYNCHRONIZE | QUERY_LIMITED
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        stack.callback(kernel.CloseHandle, handle)
        buffer = ctypes.create_unicode_buffer(32768)
        length = w.DWORD(len(buffer))
        if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(length)):
            raise ctypes.WinError(ctypes.get_last_error())
        if Path(buffer.value).resolve() != exe:
            raise ValueError("无法确认单文件程序的启动进程，请关闭程序后手动更新。")
        handles.append(handle)
    return handles


# 固定脚本；所有动态路径通过 JSON 环境变量传递，不拼接进命令。
_HELPER = r"""
$ErrorActionPreference = 'Stop'
$p = ConvertFrom-Json $env:SHOPMAP_UPDATE_JOB
Remove-Item Env:SHOPMAP_UPDATE_JOB
$dir = [IO.Path]::GetDirectoryName($p.exe)
$work = [IO.Path]::GetDirectoryName($p.asset)
$failure = $null
$lock = $null
$ownsLock = $false
$source = $null
$stage = $null
$backup = $null
try {
    foreach ($handle in $p.handles) {
        $wait = [Threading.ManualResetEvent]::new($false)
        try {
            $wait.SafeWaitHandle = [Microsoft.Win32.SafeHandles.SafeWaitHandle]::new([IntPtr]::new([long]$handle), $true)
            if (!$wait.WaitOne(120000)) { throw '旧程序未完全退出，更新已取消。' }
        } finally { $wait.Dispose() }
    }
    $lock = [Threading.Mutex]::new($false, $p.mutex)
    try { $ownsLock = $lock.WaitOne(0) } catch [Threading.AbandonedMutexException] { $ownsLock = $true }
    if (!$ownsLock) { throw '另一个更新正在进行。' }
    $old = [IO.FileInfo]::new($p.exe)
    if ($old.Length -ne [long]$p.oldSize -or $old.LastWriteTimeUtc.ToFileTimeUtc() -ne [long]$p.oldTime) {
        throw '原程序文件已改变，请重新检查版本。'
    }
    foreach ($proc in [Diagnostics.Process]::GetProcessesByName([IO.Path]::GetFileNameWithoutExtension($p.exe))) {
        try {
            if (!$proc.HasExited -and $proc.MainModule.FileName -eq $p.exe) {
                throw '同一安装目录仍有程序运行，请关闭其他窗口后重试。'
            }
        } finally { $proc.Dispose() }
    }
    $source = [IO.File]::Open($p.asset, 'Open', 'Read', 'Read')
    $hash = [Security.Cryptography.SHA256]::Create()
    try { $digest = [BitConverter]::ToString($hash.ComputeHash($source)).Replace('-', '') }
    finally { $hash.Dispose() }
    if ($source.Length -ne $p.size -or $digest -ne $p.sha256) { throw '更新附件复核失败。' }
    $env:SHOPMAP_UPDATED_VERSION = $p.version
    $env:SHOPMAP_UPDATED_EXE = $p.exe
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.UseShellExecute = $false
    if ($p.setup) {
        $start.FileName = $p.asset
        $start.Arguments = '--update-dir "' + $dir + '"'
        $start.WorkingDirectory = $work
        $installer = [Diagnostics.Process]::Start($start)
        try {
            $installer.WaitForExit()
            if ($installer.ExitCode -ne 0) { throw "安装器退出码：$($installer.ExitCode)" }
        } finally { $installer.Dispose() }
    } else {
        $stage = [IO.Path]::Combine($dir, [Guid]::NewGuid().ToString('N') + '.tmp')
        $backup = $stage + '.bak'
        $output = [IO.File]::Open($stage, 'CreateNew', 'Write', 'None')
        try { $source.Position = 0; $source.CopyTo($output); $output.Flush($true) }
        finally { $output.Dispose() }
        [IO.File]::Replace($stage, $p.exe, $backup)
        $start.FileName = $p.exe
        $start.WorkingDirectory = $dir
        try { [Diagnostics.Process]::Start($start).Dispose() }
        catch { [IO.File]::Replace($backup, $p.exe, $stage); throw }
        [IO.File]::Delete($backup)
    }
} catch { $failure = $_.Exception.Message }
finally {
    if ($source) { $source.Dispose() }
    if ($ownsLock) { $lock.ReleaseMutex() }
    if ($lock) { $lock.Dispose() }
    try {
        if ($stage) { [IO.File]::Delete($stage) }
        [IO.File]::Delete($p.asset)
        [IO.Directory]::Delete($work, $false)
    } catch { if (!$failure) { $failure = $_.Exception.Message } }
}
if ($failure) {
    (New-Object -ComObject WScript.Shell).Popup($failure, 0, '一键分发工具 · 更新未完成', 16) | Out-Null
    exit 1
}
"""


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
        mutex = hashlib.sha256(os.path.normcase(str(exe)).encode()).hexdigest()
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        encoded = b64encode(_HELPER.encode("utf-16le")).decode("ascii")
        with ExitStack() as stack:
            handles = _wait_handles(stack, exe)
            startup = subprocess.STARTUPINFO()
            startup.lpAttributeList = {"handle_list": handles}
            job = dict(exe=str(exe), asset=str(path), handles=handles,
                       size=release.size, sha256=release.sha256, version=release.version,
                       setup=release.name == _SETUP, mutex="Local\\ShopmapUpdate-" + mutex,
                       oldSize=old.st_size, oldTime=str(old.st_mtime_ns // 100 + 116444736000000000))
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith("_PYI_") and k != "_MEIPASS2"}
            env.update(SHOPMAP_UPDATE_JOB=json.dumps(job), PYINSTALLER_RESET_ENVIRONMENT="1")
            subprocess.Popen([str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive",
                              "-EncodedCommand", encoded], cwd=powershell.parent, env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True, startupinfo=startup,
                             creationflags=subprocess.CREATE_NO_WINDOW)
    except BaseException:
        discard_download(path)
        raise
