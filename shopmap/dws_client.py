"""dws 命令行封装：只保留「商品对照表自动更新」用到的能力。

- 参数数组直连 dws.exe，不经过 shell（避免 cmd 把 & 当分隔符、把 JSON 引号吃掉）
- 写操作必须显式 allow_write=True 才会加 --yes
- 读操作遇到瞬态网络错误会重试；写操作绝不自动重试
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any

from .settings import BASE_ID, NO_WINDOW, dws_binary


# dws.exe 并发调用会互相拖住（读 token 文件 / 同一后端会话），
# 实测两个线程或跨进程（GUI + 后台光合复查）同时调 dws 会互相拖超时。
# 进程内用 _DWS_LOCK，跨进程用操作系统字节锁 dws.lock 统一串行化。
_DWS_LOCK = threading.Lock()

# 随包 CLI 的 record create/update 单次最多支持 100 条；拆到 20 条是出于降低单次慢事务超时风险
# 与缩小故障核对边界的可靠性取舍，并确保实际提交边界与故障核对边界一致。
WRITE_CHUNK = 20
READBACK_DELAYS = (0, 0.5, 1.2, 2.5)
UPDATE_CONFIRM_DELAYS = (0, 1.0, 2.5, 5.0)
UPDATE_BUSY_RETRY_DELAYS = (2.0, 4.0)
PRE_EXEC_RETRY_DELAYS = (1.5, 3.5, 7.0)
_PRE_EXEC_RETRY_REASONS = frozenset({
    "等待钉钉服务响应超时",
    "未能建立网络连接",
    "连接被拒绝",
    "连接被中途断开",
    "TLS 握手超时",
    "域名解析失败",
})


@contextmanager
def dws_session_lock(*, timeout: float = 90.0):
    """进程内 + 跨进程（GUI / 后台复查）串行化 dws 调用，崩溃时 OS 自动释放文件锁。"""
    lease = None
    with _DWS_LOCK:
        try:
            from .process_state import ProcessState
            candidate = ProcessState().dws_lease()
            if candidate.acquire_wait(timeout=timeout):
                lease = candidate
        except Exception:
            lease = None
        try:
            yield
        finally:
            if lease is not None:
                try:
                    lease.release()
                except Exception:
                    pass


class DwsError(RuntimeError):
    def __init__(self, message: str, payload: Any = None):
        super().__init__(message)
        self.payload = payload


class DwsNetworkError(DwsError):
    """没有收到可确认的钉钉应答。"""


def _request_error(args, reason, allow_write, payload=None):
    operation = {
        ("aitable", "record", "query"): "按行号读取钉钉记录" if "--record-ids" in args else "查询钉钉表格",
        ("aitable", "record", "create"): "新建钉钉记录",
        ("aitable", "record", "update"): "更新钉钉记录",
        ("aitable", "field", "get"): "读取钉钉表头",
        ("auth", "status"): "检查钉钉登录状态",
    }.get(tuple(args[:3]), "执行钉钉请求")
    note = "没有收到写入确认，部分记录可能已经写入。" if allow_write else "这一次调用是只读查询。"
    return DwsNetworkError(f"{operation}：{reason}。{note}", payload)


# 仅展示错误类别；不要把含凭据的网关 URL 或命令参数放进弹窗。
_CONNECTION_ERRORS = (
    (r"no such host|name resolution|getaddrinfo|11001", "域名解析失败"),
    (r"connection refused|actively refused|10061", "连接被拒绝"),
    (r"connection reset|forcibly closed|10054", "连接被中途断开"),
    (r"tls handshake timeout", "TLS 握手超时"),
    (r"timed? ?out|deadline exceeded|超时|10060", "等待钉钉服务响应超时"),
    (r"proxyconnect|dial tcp|connectex", "未能建立网络连接"),
)

# 只读重试总次数与指数退避（总跨度 12.0s，足以跨过 HSF / 网关瞬时拥塞窗口；写操作保持 1 次绝不盲重）。
READ_ATTEMPTS = 4
READ_TRANSIENT_RETRY_DELAYS = (1.5, 3.5, 7.0)
_CURSOR_INVALID_PATTERNS = (
    r"\binvalid_cursor\b",
    r"\bcursor_snapshot_changed\b",
)

_NON_RETRYABLE_CATEGORIES = frozenset({
    "auth", "authentication", "authorization", "permission",
    "validation", "invalid_argument", "client", "usage",
})
_TRANSIENT_CATEGORIES = frozenset({
    "internal", "rate_limit", "ratelimit", "network",
    "timeout", "unavailable", "server", "transient",
})
_NON_RETRYABLE_HTTP_STATUS = frozenset({400, 401, 403, 404, 405, 422})
_TRANSIENT_HTTP_STATUS = frozenset({408, 429, 500, 502, 503, 504})
_WIN_ABNORMAL_EXIT_CODES = frozenset({1073807364, 3221225794})

EXIT_CODE_5_HINT = (
    "dws 退出码 5（疑似被安全软件如 360 主动防御/沙箱拦截子进程，"
    "请完全退出软件后手动重开，或将安装目录加入安全软件信任区）"
)
_EXIT_CODE_5_DENIED_RE = re.compile(
    r"access\s+is\s+denied|access\s+denied|permission\s+denied|拒绝访问|访问被拒绝|沙箱|主动防御",
    re.I,
)
_RETRY_EXCLUDE_TEXT_RE = re.compile(
    r"退出码\s*5|安全软件|主动防御|没有唯一行号|唯一的行号|歧义|未重复提交",
    re.I,
)

_NON_RETRYABLE_PATTERNS = (
    r"unauthoriz|\b401\b|not logged in|auth(?:entication)?[\s_-]*fail|"
    r"token[\s_-]*(?:expired|invalid|missing)|credential|未授权|未登录|登录.*失效|需要登录",
    r"forbidden|\b403\b|permission denied|access denied|无权限|没有权限",
    r"invalid_table_id|invalid_base_id|invalid_field|invalid_record|invalid_param|"
    r"invalid argument|bad request|\b400\b|\b404\b|not found|unknown flag|unknown command|"
    r"required flag|must contain|does not exist|field.*not exist|table.*not exist",
)

_TRANSIENT_DWS_PATTERNS = (
    r"hsf error",
    r"threadpool_busy|hsf[-_\s]*provider",
    r"business error:\s*success\s*=\s*false",
    r"系统繁忙|服务繁忙",
    r"base_resolution_unavailable",
    r"service unavailable|bad gateway|gateway timeout|internal server error|"
    r"temporarily unavailable|too many requests|rate[\s_-]*limit|throttl|"
    r"server busy|system busy|try again|overloaded|unexpected eof|\beof\b|"
    r"broken pipe|server closed|http[\s/:]*50[0234]|\b50[0234]\b|\b429\b|"
    r"\[aitable retry \d+/\d+\]|mcp_tool_error",
)

_TRANSIENT_WRITE_BUSY_PATTERNS = (
    r"threadpool_busy|hsf[-_\s]*provider",
    r"business error:\s*success\s*=\s*false",
    r"系统繁忙|服务繁忙",
    r"too many requests|rate[\s_-]*limit|throttl|\b429\b",
)

_SAFE_SUBCODE_DENY = (
    "TOKEN", "SECRET", "PASS", "COOKIE", "BEARER", "CREDENTIAL",
    "API_KEY", "AUTH_KEY", "KEY", "SIGN", "AK_", "SK_", "APP_",
)

_SAFE_CATEGORY_LABELS = (
    (r"unauthoriz|\b401\b|not logged in|auth(?:entication)?[\s_-]*fail|"
     r"token[\s_-]*(?:expired|invalid|missing)|credential|未授权|未登录|登录.*失效|需要登录",
     "登录或令牌失效"),
    (r"forbidden|\b403\b|permission denied|access denied|无权限|没有权限",
     "权限不足"),
    (r"invalid_table_id|invalid_base_id|invalid_field|invalid_record|invalid_param|"
     r"invalid argument|bad request|\b400\b|\b404\b|not found|unknown flag|unknown command|"
     r"required flag|must contain|does not exist|field.*not exist|table.*not exist",
     "参数或表结构错误"),
    (r"threadpool_busy|hsf[-_\s]*provider", "钉钉服务端线程池繁忙"),
    (r"business error:\s*success\s*=\s*false", "钉钉接口瞬时业务失败"),
    (r"系统繁忙|服务繁忙", "钉钉服务端繁忙"),
    (r"hsf error", "HSF 服务端异常"),
    (r"base_resolution_unavailable", "基础服务暂不可用"),
    (r"too many requests|rate[\s_-]*limit|throttl|\b429\b", "请求触发限流(429)"),
    (r"service unavailable|bad gateway|gateway timeout|internal server error|"
     r"temporarily unavailable|overloaded|server busy|system busy|http[\s/:]*50[0234]|\b50[0234]\b",
     "服务端暂不可用(5xx)"),
    (r"timed? ?out|deadline exceeded|no such host|connection refused|connection reset|"
     r"tls handshake|dial tcp|unexpected eof|\beof\b|broken pipe|server closed|超时",
     "连接或超时异常"),
    (r"mcp_tool_error", "钉钉 MCP 接口异常"),
)


def clean_env() -> dict:
    """钉钉/阿里系一律走国内直连流量。

    实测：dws.exe 是 Go 程序，只认环境变量 HTTP_PROXY/HTTPS_PROXY；
    本机环境里若被注入指向 Clash 的 127.0.0.1:7897，而 Clash 内核没起来，
    所有 dws 调用都会报 proxyconnect ... actively refused。
    """
    env = dict(os.environ)
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(k, None)
    env["NO_PROXY"] = "*"
    return env


def kill_process_tree(pid: int) -> None:
    """Windows 下强杀整个子进程树（尤其是 .cmd wrapper 派生的孙进程），防止管道句柄泄漏导致永久挂起。"""
    if not pid:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
                creationflags=NO_WINDOW,
            )
        except Exception:
            pass


def run_process_tree(cmd: list[str], *, timeout: int, env: dict | None = None) -> subprocess.CompletedProcess:
    """用独占 Job 运行 wrapper，确认其后代全部结束后才返回。"""
    from .owned_process import run as run_owned
    return run_owned(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env if env is not None else clean_env(),
        creationflags=NO_WINDOW,
        timeout=timeout,
    )


def _subcommand_key(args: list[str]) -> tuple[str, ...]:
    """提取不带标志的子命令前缀（如 ('aitable', 'record', 'create') 或 ('aitable', '+attachment-put')）。"""
    out: list[str] = []
    for a in args[:3]:
        if str(a).startswith("-"):
            break
        out.append(str(a))
    return tuple(out)


_PROBE_CACHE_LOCK = threading.Lock()
_CLI_FLAGS_CACHE: dict[tuple[str, tuple[str, ...], int], tuple[bool, bool]] = {}
_QUERY_FLAGS_CACHE: dict[tuple[str, int], frozenset[str]] = {}
_CLI_VERSION_CACHE: dict[tuple[str, int], str] = {}


def _probe_cli_flags(executable: str, subcmd: tuple[str, ...], modified_ns: int) -> tuple[bool, bool]:
    """探测真实 dws 二进制在指定子命令下是否支持 --timeout 和 --proxy（仅成功时落缓存）。"""
    if subcmd == ("aitable", "record", "query"):
        qflags = _probe_query_flags(executable, modified_ns)
        return ("--timeout" in qflags, "--proxy" in qflags)
    key = (executable, subcmd, modified_ns)
    with _PROBE_CACHE_LOCK:
        cached = _CLI_FLAGS_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        help_text = subprocess.run(
            [executable, *subcmd, "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
            env=clean_env(),
            creationflags=NO_WINDOW,
        )
        if help_text.returncode == 0:
            out = help_text.stdout or b""
            res = (
                bool(re.search(rb"(?m)^\s*--timeout\s+", out)),
                bool(re.search(rb"(?m)^\s*--proxy\s+", out)),
            )
            with _PROBE_CACHE_LOCK:
                if len(_CLI_FLAGS_CACHE) >= 32:
                    _CLI_FLAGS_CACHE.pop(next(iter(_CLI_FLAGS_CACHE)))
                _CLI_FLAGS_CACHE[key] = res
            return res
    except (OSError, subprocess.TimeoutExpired):
        pass
    return False, False


def _clear_cli_flags_cache() -> None:
    with _PROBE_CACHE_LOCK:
        _CLI_FLAGS_CACHE.clear()
        _QUERY_FLAGS_CACHE.clear()


_probe_cli_flags.cache_clear = _clear_cli_flags_cache  # type: ignore[attr-defined]


def _probe_query_flags(executable: str, modified_ns: int) -> frozenset[str]:
    """探测真实 dws 在 aitable record query 下对 --timeout/--proxy/--all/--page-limit/--limit 的支持（仅成功时落缓存）。"""
    key = (executable, modified_ns)
    with _PROBE_CACHE_LOCK:
        cached = _QUERY_FLAGS_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        help_text = subprocess.run(
            [executable, "aitable", "record", "query", "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
            env=clean_env(),
            creationflags=NO_WINDOW,
        )
        if help_text.returncode == 0:
            out = help_text.stdout or b""
            found = frozenset(
                f"--{m.group(1).decode('ascii')}"
                for m in re.finditer(rb"(?m)^\s*--(timeout|proxy|all|page-limit|limit)(?:\s|$)", out)
            )
            with _PROBE_CACHE_LOCK:
                if len(_QUERY_FLAGS_CACHE) >= 16:
                    _QUERY_FLAGS_CACHE.pop(next(iter(_QUERY_FLAGS_CACHE)))
                _QUERY_FLAGS_CACHE[key] = found
            return found
    except (OSError, subprocess.TimeoutExpired):
        pass
    return frozenset()


def _clear_query_flags_cache() -> None:
    with _PROBE_CACHE_LOCK:
        _QUERY_FLAGS_CACHE.clear()


_probe_query_flags.cache_clear = _clear_query_flags_cache  # type: ignore[attr-defined]


def _query_supports_all(executable: str | None) -> bool:
    """判断真实 dws 是否支持单进程全表拉取（--all --page-limit 0 --limit）。"""
    if not executable:
        return False
    path = Path(executable)
    try:
        if not path.is_file():
            return False
        mtime = path.stat().st_mtime_ns
    except OSError:
        return False
    flags = _probe_query_flags(str(path), mtime)
    return {"--all", "--page-limit", "--limit"}.issubset(flags)


def _probe_cli_version(executable: str, modified_ns: int) -> str:
    """轻量探测真实 dws 版本号（仅提取标准语义化版本号，仅成功时落缓存）。"""
    key = (executable, modified_ns)
    with _PROBE_CACHE_LOCK:
        cached = _CLI_VERSION_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        res = subprocess.run(
            [executable, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            env=clean_env(),
            creationflags=NO_WINDOW,
        )
        if res.returncode == 0:
            ver = ""
            first_line = (res.stdout or res.stderr or "").splitlines()[0:1]
            if first_line:
                m = re.search(r"\b(v?\d+\.\d+\.\d+(?:[.-][A-Za-z0-9]+)?)\b", first_line[0])
                if m:
                    ver = m.group(1)
            with _PROBE_CACHE_LOCK:
                if len(_CLI_VERSION_CACHE) >= 8:
                    _CLI_VERSION_CACHE.pop(next(iter(_CLI_VERSION_CACHE)))
                _CLI_VERSION_CACHE[key] = ver
            return ver
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def _clear_cli_version_cache() -> None:
    with _PROBE_CACHE_LOCK:
        _CLI_VERSION_CACHE.clear()


_probe_cli_version.cache_clear = _clear_cli_version_cache  # type: ignore[attr-defined]


def _cli_diag_tag(executable: str | None) -> str:
    """生成轻量 CLI 版本/文件名标签（仅真实文件时附加，不污染 mock 诊断）。"""
    if not executable:
        return ""
    path = Path(executable)
    try:
        if not path.is_file():
            return ""
        mtime = path.stat().st_mtime_ns
    except OSError:
        return ""
    ver = _probe_cli_version(str(path), mtime)
    return f"{path.name}({ver})" if ver else path.name


def cli_network_args(executable: str | None, args: list[str], *, http_timeout: int | None = None) -> list[str]:
    """按实际 CLI 能力补充 --timeout 与 --proxy direct（兼容旧版 CLI 与单测 mock）。"""
    if not executable:
        return []
    path = Path(executable)
    try:
        if not path.is_file():
            return []
        mtime = path.stat().st_mtime_ns
    except OSError:
        return []
    subcmd = _subcommand_key(args)
    if not subcmd:
        return []
    has_timeout, has_proxy = _probe_cli_flags(str(path), subcmd, mtime)
    extra: list[str] = []
    if has_timeout and http_timeout and "--timeout" not in args:
        extra.extend(["--timeout", str(max(5, int(http_timeout)))])
    if has_proxy and "--proxy" not in args:
        extra.extend(["--proxy", "direct"])
    return extra


def parse_json_payload(text: str) -> Any:
    """从 CLI stdout/stderr 文本中提取最后一个完整顶层 JSON 对象。"""
    i, k = text.find("{"), text.rfind("}")
    if i >= 0 and k > i:
        try:
            return json.loads(text[i:k + 1])
        except json.JSONDecodeError:
            decoder = json.JSONDecoder()
            pos = i + 1
            while pos < k:
                start = text.find("{", pos, k)
                if start < 0:
                    break
                try:
                    obj, end = decoder.raw_decode(text, start)
                    if isinstance(obj, dict) and end >= k + 1:
                        return obj
                except json.JSONDecodeError:
                    pass
                pos = start + 1
    return None


def payload_failed(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    return (
        payload.get("ok") is False
        or payload.get("success") is False
        or str(payload.get("status") or "").lower() == "error"
    )


def payload_error_message(payload: Any, fallback: str = "") -> str:
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            msg = "；".join(str(err[k]) for k in ("message", "cause") if err.get(k))
            if msg:
                return msg
        elif err:
            return str(err)
        summary = payload.get("summary")
        if summary:
            return str(summary)
    return fallback


def _extract_error_dict(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            return err
    return {}


def _extract_http_status(err: dict[str, Any]) -> int | None:
    for key in ("http_status", "httpStatus", "status_code", "statusCode"):
        val = err.get(key)
        if val is None or isinstance(val, bool):
            continue
        try:
            num = int(val)
        except (TypeError, ValueError):
            continue
        if 100 <= num <= 599:
            return num
    return None


def _extract_safe_subcode(text: str, outer_code: str = "") -> str:
    """仅从文本中提取显式声明的全大写标准错误子码，绝不回显自由文本或凭据词。"""
    if not text:
        return ""
    cleaned = re.sub(r"https?://\S+", " ", text)
    candidates: list[str] = []
    for m in re.finditer(r"\(\s*code\s*[:=]\s*([A-Z][A-Z0-9_]{2,63})\s*\)", cleaned):
        candidates.append(m.group(1))
    for m in re.finditer(r"\b([A-Z]{2,}(?:_[A-Z0-9]{2,}){1,6})\b", cleaned):
        candidates.append(m.group(1))
    for cand in candidates:
        if cand in ("MCP_TOOL_ERROR", outer_code):
            continue
        if any(deny in cand for deny in _SAFE_SUBCODE_DENY):
            continue
        return cand
    return ""


def _is_exit_code_5_blocked(returncode: int, msg: str = "") -> bool:
    """Windows 退出码 5（ERROR_ACCESS_DENIED）：无论 stdout/stderr 包含何文本，一律视为安全软件硬拦截。"""
    del msg
    return returncode == 5


def is_retryable_dws_error(exc: BaseException) -> bool:
    """仅对可安全监控退避重试的 DwsNetworkError 返回 True；鉴权/权限/退出码 5/歧义/参数错一律 False。"""
    if not isinstance(exc, DwsNetworkError):
        return False
    if getattr(exc, "returncode", None) == 5:
        return False
    msg = str(exc or "")
    if EXIT_CODE_5_HINT in msg or _RETRY_EXCLUDE_TEXT_RE.search(msg):
        return False
    payload = getattr(exc, "payload", None)
    if _is_deterministic_non_retryable(payload, msg):
        return False
    return True


def is_retryable_read_error(payload: Any, msg: str, returncode: int) -> bool:
    """判断只读 dws 调用失败是否属于可安全重试的瞬态服务端/进程异常。

    写操作严禁调用本函数决定重试；确定性错误（鉴权/权限/参数/表结构/退出码 5 拦截）优先拦截不重试。
    """
    if _is_exit_code_5_blocked(returncode, msg):
        return False
    err = _extract_error_dict(payload)
    code = str(err.get("code") or "").strip()
    category = str(err.get("category") or "").strip().lower()
    reason = str(err.get("reason") or "").strip()
    http_status = _extract_http_status(err)
    probe = "\n".join(x for x in (code, category, reason, msg or "") if x)

    if category in _NON_RETRYABLE_CATEGORIES:
        return False
    if http_status in _NON_RETRYABLE_HTTP_STATUS:
        return False
    if any(re.search(pat, probe, re.I) for pat in _NON_RETRYABLE_PATTERNS):
        return False

    if http_status in _TRANSIENT_HTTP_STATUS:
        return True
    if category in _TRANSIENT_CATEGORIES:
        return True
    if any(re.search(pat, probe, re.I) for pat in _TRANSIENT_DWS_PATTERNS):
        return True
    if returncode != 0 and (not (msg or "").strip() or returncode in _WIN_ABNORMAL_EXIT_CODES):
        return True
    return False


def safe_error_summary(exc: DwsError) -> str:
    """生成不含任何自由文本/凭据/业务内容的脱敏钉钉接口错误摘要（供错误报告写入）。"""
    err = _extract_error_dict(exc.payload)
    parts: list[str] = []

    code = str(err.get("code") or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", code):
        parts.append(f"错误码 {code}")

    category = str(err.get("category") or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", category):
        parts.append(f"类别 {category}")

    reason = str(err.get("reason") or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_.-]{1,48}", reason):
        parts.append(f"原因 {reason}")

    stage = str(err.get("stage") or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", stage):
        parts.append(f"阶段 {stage}")

    http_status = _extract_http_status(err)
    if http_status is not None:
        parts.append(f"HTTP {http_status}")

    raw_msg = payload_error_message(exc.payload)
    if not raw_msg:
        raw_msg = re.sub(r"^dws 退出码\s*-?\d+\s*[：:]\s*", "", str(exc or "")).strip()
    probe = "\n".join(x for x in (code, category, reason, raw_msg) if x)

    subcode = _extract_safe_subcode(raw_msg, outer_code=code)
    if subcode:
        parts.append(f"子码 {subcode}")

    label = next((lbl for pat, lbl in _SAFE_CATEGORY_LABELS if re.search(pat, probe, re.I)), "")
    if not label:
        if http_status == 429:
            label = "请求触发限流(429)"
        elif http_status is not None and 500 <= http_status <= 599:
            label = "服务端暂不可用(5xx)"
        elif http_status == 401:
            label = "登录或令牌失效"
        elif http_status == 403:
            label = "权限不足"
        elif http_status in (400, 404, 422):
            label = "参数或表结构错误"
        elif exc.payload is None and not raw_msg:
            label = "空回执或非 JSON 响应"
    if label:
        parts.append(f"分类 {label}")

    if parts:
        return f"钉钉接口错误（{'｜'.join(parts)}）；原始回执未收录"
    return "钉钉接口错误；原始回执未收录"


def is_proven_pre_execution_failure(payload: Any, reason: str | None) -> bool:
    """仅当 dws 结构化回执明确证明 execution_started=False 且未发出请求时返回 True。"""
    if reason not in _PRE_EXEC_RETRY_REASONS or not isinstance(payload, dict):
        return False
    err = payload.get("error")
    return (
        isinstance(err, dict)
        and err.get("execution_started") is False
        and str(err.get("stage") or "").lower() == "request"
    )


def _is_deterministic_non_retryable(payload: Any, msg: str) -> bool:
    """判断错误是否属于鉴权/权限/参数/表结构等确定性不可重试错误。"""
    err = _extract_error_dict(payload)
    code = str(err.get("code") or "").strip()
    category = str(err.get("category") or "").strip().lower()
    reason = str(err.get("reason") or "").strip()
    http_status = _extract_http_status(err)
    probe = "\n".join(x for x in (code, category, reason, msg or "") if x)
    if category in _NON_RETRYABLE_CATEGORIES:
        return True
    if http_status in _NON_RETRYABLE_HTTP_STATUS:
        return True
    return any(re.search(pat, probe, re.I) for pat in _NON_RETRYABLE_PATTERNS)


def _is_cursor_invalid_payload(payload: Any, msg: str = "") -> bool:
    """判断回执或错误文本是否表明分页游标失效/快照漂移。"""
    err = _extract_error_dict(payload)
    probe = "\n".join(
        str(x) for x in (
            err.get("code"),
            err.get("reason"),
            err.get("cause"),
            err.get("message"),
            payload_error_message(payload),
            msg,
        ) if x
    )
    return any(re.search(pat, probe, re.I) for pat in _CURSOR_INVALID_PATTERNS)


def _extract_all_partial(payload: Any) -> tuple[list[dict], str]:
    """从 --all 失败的结构化 payload 中提取已拉取 records 与续传 cursor/nextCursor。"""
    if not isinstance(payload, dict):
        return [], ""
    err = _extract_error_dict(payload)
    details = err.get("details") if isinstance(err.get("details"), dict) else {}
    incomplete = details.get("incomplete_result") if isinstance(details.get("incomplete_result"), dict) else {}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}

    for box in (incomplete, details, data):
        if not isinstance(box, dict) or not box:
            continue
        cur = box.get("cursor") or box.get("nextCursor") or details.get("cursor") or details.get("nextCursor")
        recs = box.get("records")
        if cur and isinstance(recs, list):
            return recs, str(cur)
        if cur and recs is None and box is incomplete and box.get("fetchedCount") == 0:
            return [], str(cur)
    return [], ""


def _merge_records(collected: list[dict], seen_ids: set[str], new_records: list[dict]) -> None:
    """保序拼接记录并按 recordId 去重（无 recordId 的记录原样保留）。"""
    for rec in new_records:
        if isinstance(rec, dict):
            rid = rec.get("recordId")
            if rid:
                rid_s = str(rid)
                if rid_s in seen_ids:
                    continue
                seen_ids.add(rid_s)
        collected.append(rec)


def run(args: list[str], timeout: int = 180, allow_write: bool = False) -> Any:
    exe = dws_binary()
    if not exe:
        raise DwsError(
            "找不到钉钉命令行（dws.exe）。请先安装「千问办公」客户端，"
            "安装后重新打开本程序。")
    is_all_query = (not allow_write) and ("--all" in args)
    req_cursor = ""
    if "--cursor" in args:
        idx = args.index("--cursor")
        if idx + 1 < len(args):
            req_cursor = str(args[idx + 1] or "")
    default_http_timeout = min(timeout, 60 if allow_write else (90 if is_all_query else 30))
    extra = cli_network_args(exe, args, http_timeout=default_http_timeout)
    cmd = [exe, *args, *extra, "--format", "json"]
    if allow_write:
        cmd.append("--yes")

    attempts = 1 if allow_write else READ_ATTEMPTS
    started = time.monotonic()
    total_lock_wait = 0.0
    use_tree_runner = exe.lower().endswith((".cmd", ".bat"))

    def diagnostic(error, attempt, total_attempts, returncode):
        action = " ".join(a for a in args[:3] if a in
                          {"auth", "status", "aitable", "field", "record", "get", "query", "create", "update"})
        lock_note = f"；等锁 {total_lock_wait:.1f} 秒" if total_lock_wait >= 0.1 else ""
        cli_tag = _cli_diag_tag(exe)
        cli_note = f"；CLI {cli_tag}" if cli_tag else ""
        error.request_diagnostic = (
            f"dws：{action}；{'写入' if allow_write else '只读'}；"
            f"尝试 {attempt}/{total_attempts}；耗时 {time.monotonic() - started:.1f} 秒{lock_note}；"
            f"单次进程时限 {timeout} 秒；退出码 {returncode}{cli_note}")
        return error

    payload = None
    attempt = 0
    max_attempts = attempts
    pre_exec_retries = 0
    while attempt < max_attempts:
        attempt += 1
        try:
            wait_t0 = time.monotonic()
            with dws_session_lock(timeout=max(30.0, float(timeout))):
                total_lock_wait += time.monotonic() - wait_t0
                if use_tree_runner:
                    proc = run_process_tree(cmd, timeout=timeout, env=clean_env())
                else:
                    proc = subprocess.run(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=timeout,
                        env=clean_env(),
                        creationflags=NO_WINDOW,
                    )
        except subprocess.TimeoutExpired:
            error = _request_error(args, f"钉钉命令在 {timeout} 秒内没有返回", allow_write)
            raise diagnostic(error, attempt, max_attempts, "未返回") from None
        # 退出码 5 绝对硬终止：在任何文本解析或网络错误匹配之前优先抛非网络 DwsError
        if proc.returncode == 5:
            err5 = DwsError(EXIT_CODE_5_HINT, None)
            err5.returncode = 5
            raise diagnostic(err5, attempt, max_attempts, 5)
        stdout_txt = (proc.stdout or "").strip()
        stderr_txt = (proc.stderr or "").strip()
        payload = parse_json_payload(stdout_txt)
        if payload is None and stderr_txt:
            payload = parse_json_payload(stderr_txt)
        failed = payload_failed(payload)
        if proc.returncode == 0 and not failed:
            break
        msg = payload_error_message(payload) or stderr_txt or stdout_txt
        # --all 分页若已返回结构化断点游标（且相对当前请求游标确有推进），或显式报游标失效，交回 read_table_rows 做续传/重置。
        defer_to_all_resume = False
        if is_all_query:
            if "--cursor" in args and _is_cursor_invalid_payload(payload, msg):
                defer_to_all_resume = True
            elif not _is_deterministic_non_retryable(payload, msg):
                _, resume_cursor = _extract_all_partial(payload)
                if resume_cursor and resume_cursor != req_cursor:
                    defer_to_all_resume = True

        reason = next((reason for pattern, reason in _CONNECTION_ERRORS if re.search(pattern, msg, re.I)), None)
        if reason:
            if not defer_to_all_resume and attempt < max_attempts:
                delay = READ_TRANSIENT_RETRY_DELAYS[min(attempt - 1, len(READ_TRANSIENT_RETRY_DELAYS) - 1)]
                time.sleep(delay)
                continue
            # 写操作严禁盲目重放；仅当 dws 结构化证明连 TCP/请求都尚未开始执行时，按阶梯退避安全补试。
            if allow_write and pre_exec_retries < len(PRE_EXEC_RETRY_DELAYS) and is_proven_pre_execution_failure(payload, reason):
                delay = PRE_EXEC_RETRY_DELAYS[pre_exec_retries]
                pre_exec_retries += 1
                max_attempts += 1
                time.sleep(delay)
                continue
            raise diagnostic(_request_error(args, reason, allow_write, payload), attempt, max_attempts, proc.returncode)
        if not defer_to_all_resume and not allow_write and attempt < max_attempts and is_retryable_read_error(payload, msg, proc.returncode):
            delay = READ_TRANSIENT_RETRY_DELAYS[min(attempt - 1, len(READ_TRANSIENT_RETRY_DELAYS) - 1)]
            time.sleep(delay)
            continue
        msg = re.sub(r"(https?://[^/\s\"']+)/server/[^\"'\\\s]+", r"\1/server/…", msg)
        raise diagnostic(DwsError(f"dws 退出码 {proc.returncode}：{msg[:400]}", payload),
                         attempt, max_attempts, proc.returncode)
    return payload


def auth_status() -> dict:
    return run(["auth", "status"])


def write_cells(record_id: str, cells: dict, table_id: str, *, allow_write: bool) -> dict:
    """更新单条记录的若干单元格。"""
    return write_rows([{"recordId": record_id, "cells": cells}], table_id,
                      allow_write=allow_write)


def _read_table_rows_all(table_id: str, page_size: int = 100,
                         *, field_ids: list[str] | None = None, timeout: int = 180) -> list[dict]:
    """单进程 --all --page-limit 0 全表拉取（支持断点续传、游标失效重置、空表与残缺页拦截）。"""
    collected: list[dict] = []
    seen_ids: set[str] = set()
    seen_cursors: set[str] = set()
    cursor: str | None = None
    failure_attempt = 0

    while True:
        args = [
            "aitable", "record", "query",
            "--base-id", BASE_ID,
            "--table-id", table_id,
            "--limit", str(page_size),
            "--all",
            "--page-limit", "0",
        ]
        if field_ids:
            args += ["--field-ids", ",".join(field_ids)]
        if cursor:
            args += ["--cursor", cursor]
        try:
            payload = run(args, timeout=timeout)
        except DwsError as exc:
            failure_attempt += 1
            if _is_cursor_invalid_payload(exc.payload, str(exc)):
                if failure_attempt < READ_ATTEMPTS:
                    collected.clear()
                    seen_ids.clear()
                    seen_cursors.clear()
                    cursor = None
                    delay = READ_TRANSIENT_RETRY_DELAYS[min(failure_attempt - 1, len(READ_TRANSIENT_RETRY_DELAYS) - 1)]
                    time.sleep(delay)
                    continue
                raise
            partial_recs, next_cursor = _extract_all_partial(exc.payload)
            if (
                next_cursor
                and failure_attempt < READ_ATTEMPTS
                and next_cursor not in seen_cursors
                and not _is_deterministic_non_retryable(exc.payload, str(exc))
            ):
                _merge_records(collected, seen_ids, partial_recs)
                seen_cursors.add(next_cursor)
                cursor = next_cursor
                delay = READ_TRANSIENT_RETRY_DELAYS[min(failure_attempt - 1, len(READ_TRANSIENT_RETRY_DELAYS) - 1)]
                time.sleep(delay)
                continue
            raise

        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise DwsError("钉钉没有返回完整的记录列表，不能据此判断主表为空", payload)
        # 严禁把截断页当成全表返回。
        if data.get("complete") is False or data.get("hasMore") is True:
            raise DwsError("钉钉全表查询未完成，返回数据不完整，不能作为完整表格使用", payload)
        recs = data.get("records")
        if recs is None:
            if data.get("complete") is True and data.get("fetchedCount") == 0 and not data.get("hasMore"):
                recs = []
            else:
                raise DwsError("钉钉没有返回完整的记录列表，不能据此判断主表为空", payload)
        elif not isinstance(recs, list):
            raise DwsError("钉钉没有返回完整的记录列表，不能据此判断主表为空", payload)
        _merge_records(collected, seen_ids, recs)
        # 兼容未携带 complete/hasMore 的旧式分页回执（如单测 mock run 逐页返回 nextCursor）。
        next_cur = data.get("nextCursor")
        if next_cur and data.get("complete") is not True:
            if next_cur in seen_cursors:
                raise DwsError("钉钉分页游标重复，未读完主表，请重新读取", payload)
            seen_cursors.add(next_cur)
            cursor = str(next_cur)
            continue
        return collected


def read_table_rows(table_id: str, page_size: int = 100, max_pages: int | None = None,
                    *, field_ids: list[str] | None = None, timeout: int = 180) -> list[dict]:
    """读任意一张表的全部记录（自动翻页）。

    当 max_pages is None 且真实 dws 支持 --all 时，使用单进程 --all --page-limit 0；
    否则（单页探测 max_pages=1 或旧 CLI / mock）自动回退 --page-size + --cursor 分页循环。
    """
    if max_pages is None and _query_supports_all(dws_binary()):
        return _read_table_rows_all(table_id, page_size=page_size, field_ids=field_ids, timeout=timeout)

    out: list[dict] = []
    cursor = None
    seen = set()
    while max_pages is None or len(seen) < max_pages:
        args = ["aitable", "record", "query", "--base-id", BASE_ID,
                "--table-id", table_id, "--page-size", str(page_size)]
        if field_ids:
            args += ["--field-ids", ",".join(field_ids)]
        if cursor:
            args += ["--cursor", cursor]
        payload = run(args, timeout=timeout)
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or not isinstance(data.get("records"), list):
            raise DwsError("钉钉没有返回完整的记录列表，不能据此判断主表为空")
        recs = data["records"]
        out.extend(recs)
        cursor = data.get("nextCursor")
        if not cursor:
            break
        if cursor in seen:
            raise DwsError("钉钉分页游标重复，未读完主表，请重新读取")
        seen.add(cursor)
    return out


def cell_to_text(val) -> str:
    """把单元格值压成纯文本。

    实测：单选/多选读回是 {'id':..,'name':..} 字典，附件是对象数组；
    直接 str(dict) 会把整坨 repr 塞进参数里，必须按 name 取。
    """
    if val is None:
        return ""
    if isinstance(val, dict):
        for key in ("name", "text", "link", "url", "title"):
            if val.get(key):
                return str(val[key])
        return ""
    if isinstance(val, list):
        return "，".join(cell_to_text(v) for v in val if v)
    return str(val)


@lru_cache(maxsize=4)
def _update_timeout_args(executable):
    """兼容旧调用方：按真实 CLI 能力为 update 返回 --timeout 参数。"""
    args = cli_network_args(executable, ["aitable", "record", "update"], http_timeout=60)
    if "--timeout" in args:
        idx = args.index("--timeout")
        return tuple(args[idx:idx + 2])
    return ()


def _extract_created_ids(payload: Any) -> list[str]:
    """提取 aitable record create 响应里的新建 recordId（兼容 newRecordIds / records）。"""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return []
    raw_ids = data.get("newRecordIds")
    if isinstance(raw_ids, list):
        return [str(x) for x in raw_ids if x]
    records = data.get("records")
    if isinstance(records, list):
        return [str(r.get("recordId")) for r in records if isinstance(r, dict) and r.get("recordId")]
    return []


def write_rows(rows: list[dict], table_id: str, *, allow_write: bool) -> dict:
    """批量写表。rows=[{"recordId":可选, "cells":{fieldId:值}}]

    有 recordId → update（改已有行）；没有 → create（新增行）。
    统一用 --records-file（官方指定的 Windows 长 JSON 方案）。
    单次分片控制在 WRITE_CHUNK（20 条），作为降低慢事务超时风险与缩小故障核对范围的可靠性取舍。
    """
    from .settings import work_dir

    if not rows:
        return {"ok": True, "written": 0, "created_ids": []}
    if not allow_write:
        return {"ok": True, "written": 0, "dry": True, "rows": rows, "created_ids": []}

    creates = [{"cells": r["cells"]} for r in rows if not r.get("recordId")]
    updates = [{"recordId": r["recordId"], "cells": r["cells"]}
               for r in rows if r.get("recordId")]
    created_ids: list[str] = []
    with tempfile.TemporaryDirectory(prefix="dws-write-", dir=work_dir()) as tmp_dir:
        for action, records in (("create", creates), ("update", updates)):
            for start in range(0, len(records), WRITE_CHUNK):
                tmp = Path(tmp_dir) / f"{action}_{start}.json"
                tmp.write_text(json.dumps(records[start:start + WRITE_CHUNK], ensure_ascii=False),
                               encoding="utf-8")
                args = ["aitable", "record", action, "--base-id", BASE_ID,
                        "--table-id", table_id, "--records-file", str(tmp)]
                payload = run(args, timeout=120, allow_write=True)
                if action == "create":
                    created_ids.extend(_extract_created_ids(payload))
    return {"ok": True, "written": len(rows), "created_ids": created_ids}


def poll_records(record_ids: list[str], field_ids: list[str] | None, checker, *,
                 table_id: str | None = None,
                 delays: tuple[float, ...] = READBACK_DELAYS) -> tuple[bool, Any]:
    """写后只读核对的最终一致性短退避轮询（第 1 次 0 延迟，仅在读回滞后时重读，绝不重放写）。

    checker(records) 返回 (ok: bool, detail: Any)。
    """
    last_detail: Any = None
    for delay in delays:
        if delay:
            time.sleep(delay)
        records = (read_records(record_ids, field_ids, table_id=table_id)
                   if table_id is not None else read_records(record_ids, field_ids))
        ok, detail = checker(records)
        if ok:
            return True, detail
        last_detail = detail
    return False, last_detail


def read_records(record_ids: list[str], field_ids: list[str] | None = None,
                 table_id: str | None = None, chunk: int = 40) -> list[dict]:
    """只按 recordId 读回指定行（`record query --record-ids`）。

    为什么不用 read_table_rows：写后核对只需要刚写的那几行，翻全表既慢，
    又会把历史上已发布过的行一起读进来（实测主表 6 行只要 2 行时也应只发 1 次查询）。
    """
    from .settings import MAIN_TABLE_ID

    ids = [str(i) for i in (record_ids or []) if i]
    if not ids:
        return []
    out: list[dict] = []
    tid = table_id or MAIN_TABLE_ID
    for i in range(0, len(ids), chunk):
        args = ["aitable", "record", "query", "--base-id", BASE_ID,
                "--table-id", tid, "--record-ids", ",".join(ids[i:i + chunk])]
        if field_ids:
            args += ["--field-ids", ",".join(field_ids)]
        payload = run(args)
        data = (payload or {}).get("data", {}) if isinstance(payload, dict) else {}
        out.extend(data.get("records") or [])
    return out


def _is_transient_write_busy_error(exc: DwsError) -> bool:
    """判断已有行幂等更新失败是否属于钉钉服务端偶发限流/线程池繁忙（非确定性错误）。"""
    msg = str(exc or "")
    payload = getattr(exc, "payload", None)
    if _is_deterministic_non_retryable(payload, msg):
        return False
    err = _extract_error_dict(payload)
    category = str(err.get("category") or "").strip().lower()
    http_status = _extract_http_status(err)
    if http_status == 429 or category in ("rate_limit", "ratelimit"):
        return True
    probe = "\n".join(
        str(x) for x in (
            err.get("code"),
            err.get("reason"),
            err.get("cause"),
            err.get("message"),
            payload_error_message(payload),
            msg,
        ) if x
    )
    return any(re.search(pat, probe, re.I) for pat in _TRANSIENT_WRITE_BUSY_PATTERNS)


def update_main_rows(rows: list[dict]) -> None:
    """导入和排期的已有行赋值：网络断线仅读回核对不重放；服务端偶发限流/线程池繁忙先读回核对，确认未落盘再对未生效行有限重试。"""
    from .settings import MAIN_FIELD, MAIN_TABLE_ID
    from .publish.rowstore import _cmp_key

    ids = [r["recordId"] for r in rows]
    if not all(ids) or len(set(ids)) != len(ids):
        raise DwsError("更新前未得到唯一的行号，未提交")
    option_fields = {MAIN_FIELD.get(name) for name in ("活动关键词", "光合AI标注", "抖音AI标注")}

    def matches(field, actual, wanted):
        if field == MAIN_FIELD["定时发布"]:
            return _cmp_key(actual) == _cmp_key(wanted)
        if field in option_fields and isinstance(actual, dict) and isinstance(wanted, str):
            return actual.get("name") == wanted
        return type(actual) is type(wanted) and actual == wanted

    for start in range(0, len(rows), WRITE_CHUNK):
        group = rows[start:start + WRITE_CHUNK]
        pending_group = list(group)
        busy_retry = 0
        not_sent = len(rows) - start - len(group)
        progress = f"本次更新第 {start + 1}–{start + len(group)} 行，后续 {not_sent} 行尚未提交"
        while True:
            try:
                write_rows(pending_group, MAIN_TABLE_ID, allow_write=True)
                break
            except DwsError as original:
                is_net = isinstance(original, DwsNetworkError)
                is_busy = (not is_net) and _is_transient_write_busy_error(original)
                if not is_net and not is_busy:
                    raise
                pending_ids = [row["recordId"] for row in pending_group]
                fields = list(dict.fromkeys(field for row in pending_group for field in row["cells"]))
                missing = list(pending_ids)
                for delay in UPDATE_CONFIRM_DELAYS:
                    if delay:
                        time.sleep(delay)
                    try:
                        found = read_records(pending_ids, fields, table_id=MAIN_TABLE_ID)
                    except DwsError as read_error:
                        read_summary = (
                            safe_error_summary(read_error)
                            if isinstance(read_error, DwsError)
                            else re.sub(r"https?://\S+", "[URL已省略]", str(read_error))[:120]
                        )
                        raise DwsNetworkError(f"{progress}。写入未收到确认，按行号读回也失败："
                                              f"{read_summary}。没有重新提交。") from read_error
                    cells_by_id = {}
                    for record in found:
                        rid = record.get("recordId")
                        # 同一个 ID 如果返回两次，不能据此确认。
                        cells_by_id[rid] = None if rid in cells_by_id else record.get("cells")
                    missing = []
                    for row in pending_group:
                        cells = cells_by_id.get(row["recordId"])
                        if not isinstance(cells, dict) or not row["cells"] or not all(
                            field in cells and matches(field, cells[field], wanted)
                            for field, wanted in row["cells"].items()
                        ):
                            missing.append(row["recordId"])
                    if not missing:
                        break
                if not missing:
                    break
                if is_busy and busy_retry < len(UPDATE_BUSY_RETRY_DELAYS):
                    missing_set = set(missing)
                    pending_group = [row for row in pending_group if row["recordId"] in missing_set]
                    time.sleep(UPDATE_BUSY_RETRY_DELAYS[busy_retry])
                    busy_retry += 1
                    continue
                if is_net:
                    raise DwsNetworkError(f"{progress}。{original} 按行号核对后，本组 {len(group)} 行中"
                                          f"仍有 {len(missing)} 行未确认，首个行号 {missing[0]}。没有重新提交。") from original
                raise DwsError(
                    f"{progress}。{original} 按行号核对并有限重试 {busy_retry} 次后，本组 {len(group)} 行中"
                    f"仍有 {len(missing)} 行未确认，首个行号 {missing[0]}。",
                    original.payload,
                ) from original
