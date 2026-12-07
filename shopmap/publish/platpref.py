"""行级「这行发哪个平台」偏好。

排期预览窗里每行可以勾 光合 / 抖音（同一个视频不一定两个平台都发）。
勾选结果存在 data/schedule_platforms.json：

    {"<recordId>": {"tmall": true, "douyin": false}}

③ 发布执行的初始勾选状态按它来：没记录的按「能发就勾上」处理，
所以老数据（没跑过排期预览的行）行为不变。
"""
from __future__ import annotations

import json
from pathlib import Path

from ..settings import work_dir


def _path() -> Path:
    return Path(work_dir()) / "schedule_platforms.json"


def load() -> dict:
    p = _path()
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — 文件坏了就当没有，别让发布因为一个偏好文件起不来
        return {}
    return data if isinstance(data, dict) else {}


def save(mapping: dict) -> dict:
    """合并写入（不清掉其它行已有的记录）。"""
    cur = load()
    for rid, flags in (mapping or {}).items():
        if rid:
            cur[rid] = {k: bool(v) for k, v in dict(flags).items()}
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"saved": len(mapping or {}), "total": len(cur)}


def get(rid: str) -> dict:
    return load().get(rid) or {}