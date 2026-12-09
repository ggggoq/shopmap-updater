# -*- coding: utf-8 -*-
"""本批写入的行号（recordId）。

界面读取时只回这一批，历史上已经发布过的行不进列表 —— 用户看到的应该就是
「我刚点写入的那 25 条」，而不是整张主表。文件存在 work_dir，跨重启有效。
"""
from __future__ import annotations

import datetime as _dt
import json
import tempfile
from pathlib import Path

from .settings import work_dir

FILE = "last_batch.json"


def _path():
    return work_dir() / FILE


def save(record_ids: list[str], *, meta: dict | None = None) -> dict:
    ids = [str(r) for r in (record_ids or []) if r and not str(r).startswith("pending:")]
    data = {"recordIds": ids,
            "written_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    data.update(meta or {})
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=p.parent, delete=False) as f:
        staged = Path(f.name)
    try:
        staged.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        staged.replace(p)
    finally:
        staged.unlink(missing_ok=True)
    return data


def load() -> dict:
    p = _path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def ids() -> list[str]:
    return [str(x) for x in (load().get("recordIds") or [])]


def day_labels() -> dict[str, str]:
    batch = load()
    days = batch.get("days") or []
    return {rid: days[n-1]["label"] for rid, n in (batch.get("day_by_id") or {}).items()
            if isinstance(n, int) and 1 <= n <= len(days)}


def is_current(record_id: str) -> bool:
    want = ids()
    if not want:
        return False
    return str(record_id) in set(want)


def written_at() -> str:
    return str(load().get("written_at") or "")
