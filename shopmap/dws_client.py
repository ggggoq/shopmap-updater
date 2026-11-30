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
from typing import Any

from .settings import BASE_ID, NO_WINDOW, dws_binary


class DwsError(RuntimeError):
    def __init__(self, message: str, payload: Any = None):
        super().__init__(message)
        self.payload = payload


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


def run(args: list[str], timeout: int = 180, allow_write: bool = False) -> Any:
    exe = dws_binary()
    if not exe:
        raise DwsError(
            "找不到钉钉命令行（dws.exe）。请先安装「千问办公」客户端，"
            "安装后重新打开本程序。")
    cmd = [exe, *args, "--format", "json"]
    if allow_write:
        cmd.append("--yes")

    transient = re.compile(r"proxyconnect|dial tcp|connection refused|timeout|i/o timeout", re.I)
    attempts = 1 if allow_write else 3
    payload = None
    for attempt in range(1, attempts + 1):
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, env=clean_env(),
                              creationflags=NO_WINDOW)
        text = (proc.stdout or "").strip()
        i, k = text.find("{"), text.rfind("}")
        payload = None
        if i >= 0 and k > i:
            try:
                payload = json.loads(text[i:k + 1])
            except json.JSONDecodeError:
                payload = None
        if proc.returncode == 0:
            break
        blob = json.dumps(payload, ensure_ascii=False) if payload else (proc.stderr or text)
        if attempt < attempts and transient.search(blob or ""):
            continue
        msg = (payload or {}).get("error", {}).get("message") if isinstance(payload, dict) else None
        raise DwsError(f"dws 退出码 {proc.returncode}：{msg or (blob or '')[:400]}", payload)
    if isinstance(payload, dict):
        if payload.get("ok") is False or payload.get("success") is False:
            raise DwsError(f"dws 业务失败：{json.dumps(payload.get('error'), ensure_ascii=False)[:400]}", payload)
    return payload


def auth_status() -> dict:
    return run(["auth", "status"])


def write_rows(rows: list[dict], table_id: str, *, allow_write: bool) -> dict:
    """批量写表。rows=[{"recordId":可选, "cells":{fieldId:值}}]

    有 recordId → update（改已有行）；没有 → create（新建行）。
    统一用 --records-file（官方指定的 Windows 长 JSON 方案）。
    """
    from .settings import work_dir

    if not rows:
        return {"ok": True, "written": 0}
    if not allow_write:
        return {"ok": True, "written": 0, "dry": True, "rows": rows}

    creates = [{"cells": r["cells"]} for r in rows if not r.get("recordId")]
    updates = [{"recordId": r["recordId"], "cells": r["cells"]}
               for r in rows if r.get("recordId")]
    tmp_dir = work_dir()
    written = 0
    if creates:
        tmp = tmp_dir / "_create_batch.json"
        tmp.write_text(json.dumps(creates, ensure_ascii=False), encoding="utf-8")
        run(["aitable", "record", "create", "--base-id", BASE_ID,
             "--table-id", table_id, "--records-file", str(tmp)], allow_write=True)
        written += len(creates)
        tmp.unlink(missing_ok=True)
    if updates:
        tmp = tmp_dir / "_update_batch.json"
        tmp.write_text(json.dumps(updates, ensure_ascii=False), encoding="utf-8")
        run(["aitable", "record", "update", "--base-id", BASE_ID,
             "--table-id", table_id, "--records-file", str(tmp)], allow_write=True)
        written += len(updates)
        tmp.unlink(missing_ok=True)
    return {"ok": True, "written": written}


def write_cells(record_id: str, cells: dict, table_id: str, *, allow_write: bool) -> dict:
    """更新单条记录的若干单元格。"""
    return write_rows([{"recordId": record_id, "cells": cells}], table_id,
                      allow_write=allow_write)


def read_table_rows(table_id: str, page_size: int = 100, max_pages: int = 40) -> list[dict]:
    """读任意一张表的全部记录（自动翻页）。翻页参数是 --cursor，取上一页的 nextCursor。"""
    out: list[dict] = []
    cursor = None
    for _ in range(max_pages):
        args = ["aitable", "record", "query", "--base-id", BASE_ID,
                "--table-id", table_id, "--page-size", str(page_size)]
        if cursor:
            args += ["--cursor", cursor]
        payload = run(args)
        data = (payload or {}).get("data", {}) if isinstance(payload, dict) else {}
        recs = data.get("records") or []
        out.extend(recs)
        cursor = data.get("nextCursor")
        if not recs or not cursor:
            break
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


def write_rows(rows: list[dict], table_id: str, *, allow_write: bool) -> dict:
    """批量写表。rows=[{"recordId":可选, "cells":{fieldId:值}}]

    有 recordId → update（改已有行）；没有 → create（新增行）。
    统一用 --records-file（官方指定的 Windows 长 JSON 方案）。
    """
    from .settings import work_dir

    if not rows:
        return {"ok": True, "written": 0}
    if not allow_write:
        return {"ok": True, "written": 0, "dry": True, "rows": rows}

    creates = [{"cells": r["cells"]} for r in rows if not r.get("recordId")]
    updates = [{"recordId": r["recordId"], "cells": r["cells"]}
               for r in rows if r.get("recordId")]
    tmp_dir = work_dir()
    written = 0
    if creates:
        tmp = tmp_dir / "_create_batch.json"
        tmp.write_text(json.dumps(creates, ensure_ascii=False), encoding="utf-8")
        run(["aitable", "record", "create", "--base-id", BASE_ID,
             "--table-id", table_id, "--records-file", str(tmp)], allow_write=True)
        written += len(creates)
        tmp.unlink(missing_ok=True)
    if updates:
        tmp = tmp_dir / "_update_batch.json"
        tmp.write_text(json.dumps(updates, ensure_ascii=False), encoding="utf-8")
        run(["aitable", "record", "update", "--base-id", BASE_ID,
             "--table-id", table_id, "--records-file", str(tmp)], allow_write=True)
        written += len(updates)
        tmp.unlink(missing_ok=True)
    return {"ok": True, "written": written}
