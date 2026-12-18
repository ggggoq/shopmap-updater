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
PRE_EXEC_RETRY_DELAYS = (1.0, 2.0, 4.0)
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


@lru_cache(maxsize=32)
def _probe_cli_flags(executable: str, subcmd: tuple[str, ...], modified_ns: int) -> tuple[bool, bool]:
    """探测真实 dws 二进制在指定子命令下是否支持 --timeout 和 --proxy。"""
    del modified_ns
    try:
        help_text = subprocess.run(
            [executable, *subcmd, "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            env=clean_env(),
            creationflags=NO_WINDOW,
        )
        if help_text.returncode == 0:
            out = help_text.stdout or b""
            has_timeout = bool(re.search(rb"(?m)^\s*--timeout\s+", out))
            has_proxy = bool(re.search(rb"(?m)^\s*--proxy\s+", out))
            return has_timeout, has_proxy
    except (OSError, subprocess.TimeoutExpired):
        pass
    return False, False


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
    """从 CLI stdout/stderr 文本中提取最后一个完整 JSON 对象。"""
    i, k = text.find("{"), text.rfind("}")
    if i >= 0 and k > i:
        try:
            return json.loads(text[i:k + 1])
        except json.JSONDecodeError:
            return None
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


def run(args: list[str], timeout: int = 180, allow_write: bool = False) -> Any:
    exe = dws_binary()
    if not exe:
        raise DwsError(
            "找不到钉钉命令行（dws.exe）。请先安装「千问办公」客户端，"
            "安装后重新打开本程序。")
    default_http_timeout = min(timeout, 60 if allow_write else 30)
    extra = cli_network_args(exe, args, http_timeout=default_http_timeout)
    cmd = [exe, *args, *extra, "--format", "json"]
    if allow_write:
        cmd.append("--yes")

    attempts = 1 if allow_write else 3
    started = time.monotonic()
    total_lock_wait = 0.0
    use_tree_runner = exe.lower().endswith((".cmd", ".bat"))

    def diagnostic(error, attempt, total_attempts, returncode):
        action = " ".join(a for a in args[:3] if a in
                          {"auth", "status", "aitable", "field", "record", "get", "query", "create", "update"})
        lock_note = f"；等锁 {total_lock_wait:.1f} 秒" if total_lock_wait >= 0.1 else ""
        error.request_diagnostic = (
            f"dws：{action}；{'写入' if allow_write else '只读'}；"
            f"尝试 {attempt}/{total_attempts}；耗时 {time.monotonic() - started:.1f} 秒{lock_note}；"
            f"单次进程时限 {timeout} 秒；退出码 {returncode}")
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
        text = (proc.stdout or proc.stderr or "").strip()
        payload = parse_json_payload(text)
        failed = payload_failed(payload)
        if proc.returncode == 0 and not failed:
            break
        msg = payload_error_message(payload) or proc.stderr or text
        reason = next((reason for pattern, reason in _CONNECTION_ERRORS if re.search(pattern, msg, re.I)), None)
        if reason:
            if attempt < max_attempts:
                time.sleep(0.8 * attempt)
                continue
            # 写操作严禁盲目重放；仅当 dws 结构化证明连 TCP/请求都尚未开始执行时，按阶梯退避安全补试。
            if allow_write and pre_exec_retries < len(PRE_EXEC_RETRY_DELAYS) and is_proven_pre_execution_failure(payload, reason):
                delay = PRE_EXEC_RETRY_DELAYS[pre_exec_retries]
                pre_exec_retries += 1
                max_attempts += 1
                time.sleep(delay)
                continue
            raise diagnostic(_request_error(args, reason, allow_write, payload), attempt, max_attempts, proc.returncode)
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


def read_table_rows(table_id: str, page_size: int = 100, max_pages: int | None = None,
                    *, field_ids: list[str] | None = None, timeout: int = 180) -> list[dict]:
    """读任意一张表的全部记录（自动翻页）。翻页参数是 --cursor，取上一页的 nextCursor。"""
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


def update_main_rows(rows: list[dict]) -> None:
    """导入和排期的已有行赋值：回执丢失只核对目标值，不重放 update。"""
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
        try:
            write_rows(group, MAIN_TABLE_ID, allow_write=True)
        except DwsNetworkError as original:
            group_ids = ids[start:start + len(group)]
            fields = list(dict.fromkeys(field for row in group for field in row["cells"]))
            not_sent = len(rows) - start - len(group)
            progress = f"本次更新第 {start + 1}–{start + len(group)} 行，后续 {not_sent} 行尚未提交"
            for delay in UPDATE_CONFIRM_DELAYS:
                if delay:
                    time.sleep(delay)
                try:
                    found = read_records(group_ids, fields, table_id=MAIN_TABLE_ID)
                except DwsError as read_error:
                    raise DwsNetworkError(f"{progress}。写入未收到确认，按行号读回也失败："
                                          f"{read_error}。没有重新提交。") from read_error
                cells_by_id = {}
                for record in found:
                    rid = record.get("recordId")
                    # 同一个 ID 如果返回两次，不能据此确认。
                    cells_by_id[rid] = None if rid in cells_by_id else record.get("cells")
                missing = []
                for row in group:
                    cells = cells_by_id.get(row["recordId"])
                    if not isinstance(cells, dict) or not row["cells"] or not all(
                        field in cells and matches(field, cells[field], wanted)
                        for field, wanted in row["cells"].items()
                    ):
                        missing.append(row["recordId"])
                if not missing:
                    break
            else:
                raise DwsNetworkError(f"{progress}。{original} 按行号核对后，本组 {len(group)} 行中"
                                      f"仍有 {len(missing)} 行未确认，首个行号 {missing[0]}。没有重新提交。") from original
