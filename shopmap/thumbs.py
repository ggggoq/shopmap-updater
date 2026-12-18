# -*- coding: utf-8 -*-
"""款号 → 主图缩略图（预览窗用）。

预览窗要「清晰看到图片」，而 Tk 的 ttk.Treeview 不能给单元格放图，
所以预览改成自绘列表（Canvas + Frame），这里负责把每张主图做成统一尺寸的 PNG 缩略图。

图片来源优先级（都已在别处下载过的话直接命中，不再联网）：
    data/xhc_pics/<款号>.jpg  →  data/material_pics/<款号>.jpg  →  抖店目录里的主图 URL 现下
缩略图缓存：data/thumbs/<款号>_<size>.png（改过尺寸会自动重建）
"""
from __future__ import annotations

from pathlib import Path

from .settings import work_dir

THUMB_SIZE = 170          # 预览窗里图片的边长（像素）
_cache: dict[str, "object"] = {}   # 进程内缓存：款号 → 缩略图路径(str) 或 None


def _src_file(kuanhao: str) -> Path | None:
    base = work_dir()
    for sub in ("xhc_pics", "material_pics", "pics"):
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            p = base / sub / f"{kuanhao}{ext}"
            if p.is_file() and p.stat().st_size > 1024:
                return p
    return None


def _fetch_src(kuanhao: str, log=None, video_path=None) -> Path | None:
    """本地没有就从抖店目录现下一张，仍没有时从视频抽帧兜底。"""
    try:
        from . import material_importer as mi
        pics = mi.catalog_pics(auto_fetch=False)
        url = (pics or {}).get(kuanhao, "")
        if url:
            if log:
                log(f"  正在下载款号 {kuanhao} 的主图…")
            p = mi.download_pic(kuanhao, url, log=log)
            if p is not None:
                return p
        if video_path:
            return mi.extract_video_frame(video_path, kuanhao, log=log)
        return None
    except Exception:
        return None


def thumb(kuanhao: str, size: int = THUMB_SIZE, log=None, *, video_path=None) -> Path | None:
    """返回缩略图 PNG 路径；拿不到图返回 None（预览窗会用占位图）。"""
    kh = (kuanhao or "").strip().upper()
    if not kh:
        return None
    key = f"{kh}_{size}"
    if key in _cache and _cache[key] is not None:
        return _cache[key]

    out = work_dir() / "thumbs" / f"{key}.png"
    if out.is_file() and out.stat().st_size > 512:
        _cache[key] = out
        return out

    src = _src_file(kh) or _fetch_src(kh, log=log, video_path=video_path)
    if not src:
        return None

    try:
        from PIL import Image
    except Exception:
        return None

    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(src) as im:
            im = im.convert("RGB")
            im.thumbnail((size, size), Image.LANCZOS)
            canvas = Image.new("RGB", (size, size), (245, 245, 245))
            canvas.paste(im, ((size - im.width) // 2, (size - im.height) // 2))
            canvas.save(out, "PNG")
        _cache[key] = out
        return out
    except Exception:
        return None


def prepare(kuanhaos: list[str], size: int = THUMB_SIZE, log=None, *, videos: dict | None = None) -> dict:
    """批量生成（同款号只做一次），返回 {款号: 路径或 None}。"""
    videos = videos or {}
    out: dict[str, Path | None] = {}
    todo = []
    for kh in kuanhaos:
        kh = (kh or "").strip().upper()
        if kh and kh not in out and kh not in todo:
            todo.append(kh)
    for kh in todo:
        out[kh] = thumb(kh, size, log=log, video_path=videos.get(kh))
    return out


def cover(kuanhao: str, w: int, h: int, log=None, *, video_path=None) -> Path | None:
    """按 object-fit:cover 裁成 w×h（排期弹窗 96×128、检查内容 124×165 用）。"""
    kh = (kuanhao or "").strip().upper()
    if not kh:
        return None
    key = f"{kh}_{w}x{h}"
    if key in _cache and _cache[key] is not None:
        return _cache[key]
    out = work_dir() / "thumbs" / f"{key}.png"
    if out.is_file() and out.stat().st_size > 512:
        _cache[key] = out
        return out
    src = _src_file(kh) or _fetch_src(kh, log=log, video_path=video_path)
    if not src:
        return None
    try:
        from PIL import Image
    except Exception:
        return None
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(src) as im:
            im = im.convert("RGB")
            ratio = max(w / im.width, h / im.height)
            nw, nh = max(w, int(im.width * ratio + 0.5)), max(h, int(im.height * ratio + 0.5))
            im = im.resize((nw, nh), Image.LANCZOS)
            left, top = (nw - w) // 2, (nh - h) // 2
            im = im.crop((left, top, left + w, top + h))
            im.save(out, "PNG")
        _cache[key] = out
        return out
    except Exception:
        return None


def prepare_cover(kuanhaos: list[str], w: int, h: int, log=None, *, videos: dict | None = None) -> dict:
    from .lifecycle import checkpoint
    videos = videos or {}
    out: dict[str, Path | None] = {}
    for kh in kuanhaos:
        checkpoint()
        kh = (kh or "").strip().upper()
        if kh and kh not in out:
            out[kh] = cover(kh, w, h, log=log, video_path=videos.get(kh))
    return out

def rounded(path, w: int, h: int, r: int) -> "Path | None":
    """把已裁好的 w×h 图加上圆角（radius r），白底，模拟 CSS border-radius。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    src = Path(str(path))
    if not src.is_file():
        return None
    out = src.with_name(f"{src.stem}_r{r}.png")
    if out.is_file() and out.stat().st_size > 256:
        return out
    try:
        im = Image.open(src).convert("RGB")
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=r, fill=255)
        canvas = Image.new("RGB", (w, h), (255, 255, 255))
        canvas.paste(im, (0, 0), mask)
        canvas.save(out, "PNG")
        return out
    except Exception:
        return None
