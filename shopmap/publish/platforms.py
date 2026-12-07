"""三平台发布层：参数构造 + 发布后反查。

设计要点（都是实测结论）：
- 光合：mpau 点完发布只打日志，必须在作品管理按标题反查（guanghe_lookup）。
- 抖音：mpau 的"成功"是导航到 content/manage 页；作品ID 来自
  `creator.douyin.com/janus/douyin/creator/pc/work_list` 接口响应里的 aweme_id。
- 小红书：mpau 的"成功"是导航到 /publish/success；作品ID 来自笔记管理页卡片上
  `data-impression` JSON 里的 noteTarget.value.noteId。
- **小红书没有 --dry-run**：mpau 的 xiaohongshu upload-video 压根没有这个参数，
  "不点发布"是靠 XHS_MANUAL_PUBLISH=1 让上传器停在填完表那一步实现的。
  所以小红书的"演练"= 脚本照样弹窗等人点，只是脚本自己不点。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path

from patchright.async_api import async_playwright

from ..settings import (NO_WINDOW, PLATFORM_FIELD, chromium_path, ffmpeg_exe,
                        mpau_cookie, mpau_prefix, work_dir)

TMALL_TITLE_MAX = 30
TMALL_DESC_MAX = 1000
XHS_TITLE_MAX = 20

PLATFORMS: dict[str, dict] = {
    "tmall": {
        "label": "光合",
        "cli": "tmall",
        "supports_dry_run": True,
        # 创作者声明（实测选项：内容无需标注 / 含AI生成内容 / 含虚构演绎内容 /
        #   内容为转载 / 个人观点，仅供参考 / 内容含营销信息）。文案由 AI 生成 → 必须选「含AI生成内容」。
        "declaration": "含AI生成内容",
        "success_marks": ("视频已提交发布",),
    },
    "douyin": {
        "label": "抖音",
        "cli": "douyin",
        "supports_dry_run": True,
        # 抖音 4月/7.8 新规要求 AI 参与（画面/文案/配音/剪辑任一）都要主动声明，
        # 漏标会扣健康分→限制挂车权限并冻结带货收益。我们的文案是 AI 生成的，必须标。
        "declaration": "内容由AI生成",
        "success_marks": ("视频发布成功",),
    },
    "xiaohongshu": {
        "label": "小红书",
        "cli": "xiaohongshu",
        # 脚本填好表 + 弹出浏览器窗口，最后一下由真人点。
        # 所以「演练」= 只填表不提交，脚本照样把窗口弹出来等人。
        "supports_dry_run": True,
        "manual_publish": True,      # 绝不代点发布，必须真人点
        "cli_dry_run": False,        # mpau 侧没有 --dry-run 参数
        "declaration": "笔记含AI合成内容",
        "success_marks": ("视频发布成功", "检测到你已手动点下"),
    },
}

# 平台在主表里的列（status/workid/fail/link/decl）从 settings 注入，
# 这样改表结构只改一处。
for _key, _pf in PLATFORMS.items():
    _cols = PLATFORM_FIELD.get(_key, {})
    _pf["status"] = _cols.get("status", "")
    _pf["workid"] = _cols.get("workid", "")
    _pf["fail"] = _cols.get("fail", "")
    _pf["link"] = _cols.get("link")
    _pf["decl_field"] = _cols.get("decl", "")

PLATFORM_ORDER = ["tmall", "douyin", "xiaohongshu"]


def cookie_path(platform: str, account: str = "") -> Path:
    """mpau 的账号 cookie：cookies/<platform>_<账号名>.json。"""
    return mpau_cookie(platform, account)


DY_MANAGE_URL = "https://creator.douyin.com/creator-micro/content/manage"
XHS_MANAGE_URL = "https://creator.xiaohongshu.com/new/note-manager"

# 抖音上传 4K60 原片时，「检测中」会跑好几分钟（实测 34MB/4K60 超过 220 秒仍未结束），
# 压到 1080p 后 69 秒走完全流程。所以抖音这一路统一先压一版再用。
DOUYIN_CACHE_DIR = work_dir() / "douyin_upload"
DOUYIN_MAX_BYTES = 20 * 1024 * 1024


class PlatformError(ValueError):
    """发布前校验不通过。"""


def _fmt_schedule(raw: str) -> str | None:
    """表里 date 单元格回读形如 2026-11-25T14:13:00+08:00，转成 mpau 要的 'YYYY-MM-DD HH:MM'。"""
    if not raw:
        return None
    text = raw.replace("T", " ")[:16]
    try:
        datetime.strptime(text, "%Y-%m-%d %H:%M")
    except ValueError as exc:
        raise PlatformError(f"定时发布时间格式无法解析：{raw!r}") from exc
    return text


def _effective_tags(desc: str, tags: str) -> str:
    """正文自带 # 话题时忽略话题列，避免同一批标签堆两套（光合/抖音/小红书同理）。"""
    if not tags.strip():
        return ""
    if "#" in desc or "＃" in desc:
        return ""
    return tags.strip()


# 「不声明」时各平台的行为不同（mpau 侧实测），所以一律**不传** --declaration，让 mpau 用它自己的默认值：
#   光合   默认「内容无需标注」   → 就是不声明的状态
#   抖音   默认「无需添加自主声明」→ 就是不声明的状态
#   小红书 默认空               → 上传器直接跳过声明选择
AI_FLAG_NEED = "需要标注"
AI_FLAG_NO = "无需标注"


def declaration_for(platform: str, ai_flag: str) -> str:
    """按表格里的「<平台>-AI标注」列决定这次发什么声明。

    留空按「需要标注」处理（偏严的一侧）：平台规则是"漏标会被罚，主动标注不掉流量"，
    宁可多标。反过来漏标的代价是扣健康分 → 限制挂车权限并冻结带货收益。
    """
    pf = PLATFORMS[platform]
    flag = (ai_flag or "").strip()
    if flag == AI_FLAG_NO:
        return ""
    return pf.get("declaration", "")


def declaration_label(platform: str, ai_flag: str) -> str:
    """给人看的声明说明（写日志/扫描输出用）。"""
    decl = declaration_for(platform, ai_flag)
    return decl or "不声明"


def ensure_douyin_copy(video: Path, platform: str = "douyin") -> Path:
    """短视频平台：超过 20MB 就先转成 1080x1920 H.264 30fps，再上传。

    实测结论（2026-11-24）：
    - 34MB / HEVC / 2160x3840 / 60fps 原片：抖音「检测中」跑 220 秒仍未结束；
    - 同一内容压成 2.56MB / H.264 / 1080x1920 / 30fps：69 秒走完全流程。
    所以不是"文件坏了"，而是大文件在平台侧处理太慢。
    产物按平台落 data/upload_cache/<platform>/，源文件更新后重新生成。
    """
    if not video.is_file():
        raise PlatformError(f"视频路径不存在：{video}")
    size = video.stat().st_size
    if size <= DOUYIN_MAX_BYTES:
        return video
    ffmpeg = ffmpeg_exe()
    if not ffmpeg.is_file():
        raise PlatformError(f"视频 {size/1048576:.1f}MB 超过 20MB 需要压缩，但找不到 ffmpeg：{ffmpeg}")

    cache_dir = work_dir() / "upload_cache" / platform
    cache_dir.mkdir(parents=True, exist_ok=True)
    out = cache_dir / f"{video.stem}_1080p.mp4"
    if out.is_file() and out.stat().st_mtime >= video.stat().st_mtime and out.stat().st_size > 0:
        return out

    cmd = [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
           "-i", str(video), "-vf", "scale=1080:1920", "-r", "30",
           "-c:v", "libx264", "-preset", "medium", "-crf", "23", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out)]
    print(f"   [{platform}] 源文件 {size/1048576:.1f}MB，先压缩到 1080p ...")
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800,
                          creationflags=NO_WINDOW)
    if proc.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
        raise PlatformError(f"ffmpeg 压缩失败：{proc.stderr[-300:]}")
    print(f"   [{platform}] 压缩完成 {out.stat().st_size/1048576:.2f}MB -> {out}")
    return out


def build_args(platform: str, *, account: str, video: str, title: str, desc: str,
               tags: str, schedule: str, dry_run: bool,
               goods_id: str = "", activity_topic: str = "",
               douyin_product_link: str = "", douyin_product_title: str = "",
               declaration: str | None = None) -> list[str]:
    pf = PLATFORMS[platform]
    prefix = mpau_prefix()
    if not Path(prefix[0]).is_file():
        raise PlatformError(f"找不到 mpau：{prefix[0]}")
    vfile = Path(video)
    if not vfile.exists():
        raise PlatformError(f"视频路径不存在或不可达：{video}")
    if vfile.is_dir():
        raise PlatformError(f"「视频绝对路径」填的是目录，必须是具体 .mp4 文件：{video}")
    if platform in ("douyin", "xiaohongshu"):
        vfile = ensure_douyin_copy(vfile, platform)
    title = title.strip()
    if not title:
        raise PlatformError("标题为空，可能是「点击生成」还没执行")

    if platform == "tmall" and len(title) > TMALL_TITLE_MAX:
        raise PlatformError(f"标题 {len(title)} 字，超过光合上限 {TMALL_TITLE_MAX} 字")
    if platform == "xiaohongshu" and len(title) > XHS_TITLE_MAX:
        raise PlatformError(f"标题 {len(title)} 字，超过小红书上限 {XHS_TITLE_MAX} 字")

    eff_tags = _effective_tags(desc, tags)
    if platform == "xiaohongshu":
        # 小红书的正文里写 #xxx 只是纯文本，**不会**自动变成话题；
        # 必须由 --tags 逐个从候选里选出来才会成标签。
        # 所以这里不去重（反而忽略"正文含 # 就忽略话题列"那条通用规则），
        # 并把正文里的 # 话题文本剥掉，避免同一批标签在正文和话题里各出现一遍。
        desc = re.sub(r"[#＃][^\s#＃]+", " ", desc).strip()
        eff_tags = tags.strip()
    if platform == "tmall":
        body = desc
        if eff_tags:
            body += "".join(f" #{t.strip()}" for t in re.split(r"[,，]", eff_tags) if t.strip())
        if len(body) > TMALL_DESC_MAX:
            raise PlatformError(f"正文+话题 {len(body)} 字，超过光合上限 {TMALL_DESC_MAX} 字")
        if goods_id.strip() and not re.fullmatch(r"\d{6,20}", goods_id.strip()):
            raise PlatformError(f"商品ID 必须是 6~20 位纯数字，实际 {goods_id!r}")

    # 小红书首发需要扫码验证身份，headless 下没人能扫；
    # 且平台禁止工具代点发布，所以这一路必须 headed + 真人点发布。
    if platform == "xiaohongshu":
        _mode_flag = "--headed"
    else:
        _mode_flag = "--headed" if os.environ.get("MPAU_HEADED") == "1" else "--headless"
    args = prefix + [pf["cli"], "upload-video",
            "--account", account or "main",
            "--file", str(vfile.resolve()),
            "--title", title, _mode_flag]
    if desc.strip():
        args += ["--desc", desc.strip()]
    if eff_tags:
        args += ["--tags", eff_tags]
    if platform == "tmall" and goods_id.strip():
        args += ["--goods-id", goods_id.strip()]
    if platform == "tmall" and activity_topic.strip():
        args += ["--activity-topic", activity_topic.strip()]

    # 抖音挂商品：mpau 是「视频发布页上填商品链接 + 弹窗填商品短标题」，
    # 产物仍是带带货链接的视频作品，不是独立的「商品卡」内容形式。
    if platform == "douyin":
        link = douyin_product_link.strip()
        short = douyin_product_title.strip()
        if link and not short:
            raise PlatformError("填了「抖音-商品链接」就必须同时填「抖音-商品短标题」（页面要求两者成对）")
        if short and not link:
            raise PlatformError("填了「抖音-商品短标题」就必须同时填「抖音-商品链接」")
        if short:
            if len(short) > 10:
                raise PlatformError(f"抖音商品短标题 {len(short)} 字，超过平台上限 10 字")
            args += ["--product-link", link, "--product-title", short]
    # 自主声明：文案由 AI 生成 → 按各平台新规主动声明。
    # declaration=None 表示用平台默认；传 "" 表示这一条**不**声明。
    decl = pf.get("declaration", "") if declaration is None else declaration
    if decl:
        args += ["--declaration", decl]
    sched = _fmt_schedule(schedule)
    if sched:
        args += ["--schedule", sched]
    if dry_run and pf.get("cli_dry_run", True):
        args += ["--dry-run"]
    return args


# ---------------- 反查 ----------------

def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def search_key(title: str) -> str:
    """取标题里被标点/空格切分后的最长片段做匹配关键词。

    实测教训：把标点删掉再拼接会造出原文里不存在的串（如"灰粉撞色这身自带小主"），
    平台按连续文本匹配便永远搜不到；而带 emoji 的整标题同样搜不到。
    """
    parts = [p for p in re.split(r"[\s,，。.!！?？~～、:：;；\"'“”‘’()（）\[\]【】#＃🌸✨🧣|/\\-]+", title) if p]
    return max(parts, key=len) if parts else _norm(title)


DY_JS = """() => {
  const cards = Array.from(document.querySelectorAll('[class*="video-card-v2"]'));
  return cards.slice(0, 30).map(c => (c.innerText || '').replace(/\\n/g, ' | ').slice(0, 300));
}"""

XHS_JS = """() => {
  const cards = Array.from(document.querySelectorAll('.note-card')).slice(0, 30);
  return cards.map(c => {
    const el = c.querySelector('[data-impression]') || c;
    return {
      text: (c.innerText || '').replace(/\\n/g, ' | ').slice(0, 300),
      impression: el.getAttribute('data-impression') || '',
    };
  });
}"""


def _dy_state_text(it: dict) -> str:
    """把抖音 work_list 的状态标志位压成一句人话（接口返回的是字典，不能直接写进表格）。"""
    if it.get("is_delete"):
        return "已删除"
    if it.get("is_prohibited"):
        return "违规下架"
    if it.get("in_reviewing"):
        return "审核中"
    return "已发布"


def _walk_items(obj, out):
    if isinstance(obj, dict):
        if "aweme_id" in obj and any(k in obj for k in ("desc", "item_title", "title")):
            out.append(obj)
        for v in obj.values():
            _walk_items(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _walk_items(v, out)


async def _lookup_douyin(title: str, account: str = "main") -> dict:
    cpath = cookie_path("douyin", account)
    if not cpath.is_file():
        return {"found": False, "work_id": "", "when": "", "state": "", "scheduled": False,
                "reason": f"抖音账号 {account} 的 cookie 不存在：{cpath}", "desc": ""}
    storage = json.loads(cpath.read_text(encoding="utf-8"))
    key = search_key(title)
    items: list[dict] = []

    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path=chromium_path(), headless=True,
                                    args=["--no-proxy-server", "--disable-blink-features=AutomationControlled"])
        ctx = await b.new_context(storage_state=storage, viewport={"width": 1500, "height": 950})
        page = await ctx.new_page()

        async def on_resp(resp):
            try:
                if "work_list" not in resp.url:
                    return
                data = await resp.json()
                found: list[dict] = []
                _walk_items(data, found)
                items.extend(found)
            except Exception:
                pass

        page.on("response", on_resp)
        try:
            await page.goto(DY_MANAGE_URL, wait_until="domcontentloaded", timeout=90000)
            await page.wait_for_timeout(12000)
            cards = await page.evaluate(DY_JS)
        finally:
            await ctx.close()
            await b.close()

    for it in items:
        desc = str(it.get("desc") or it.get("item_title") or it.get("title") or "")
        if key and key in _norm(desc):
            when = it.get("create_time") or it.get("publish_time") or ""
            if isinstance(when, (int, float)) and when > 0:
                when = datetime.fromtimestamp(when).strftime("%Y-%m-%d %H:%M")
            return {"found": True, "work_id": str(it.get("aweme_id")), "when": str(when),
                    "state": _dy_state_text(it), "scheduled": False,
                    "reason": "ok", "desc": desc[:80]}
    matched_card = next((c for c in cards if key and key in _norm(c)), "")
    if matched_card:
        return {"found": False, "work_id": "", "when": "", "state": "页面有该作品但接口未取到ID",
                "scheduled": False, "reason": f"接口未匹配到ID，卡片文本：{matched_card[:80]}",
                "desc": matched_card[:80]}
    return {"found": False, "work_id": "", "when": "", "state": "", "scheduled": False,
            "reason": f"作品管理前 30 条里没有含「{key}」的作品（接口条目 {len(items)} 个）",
            "desc": ""}


async def _lookup_xhs(title: str, account: str = "main") -> dict:
    cpath = cookie_path("xiaohongshu", account)
    if not cpath.is_file():
        return {"found": False, "work_id": "", "when": "", "state": "", "scheduled": False,
                "reason": f"小红书账号 {account} 的 cookie 不存在：{cpath}", "desc": ""}
    storage = json.loads(cpath.read_text(encoding="utf-8"))
    key = search_key(title)
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path=chromium_path(), headless=True,
                                    args=["--no-proxy-server", "--disable-blink-features=AutomationControlled"])
        ctx = await b.new_context(storage_state=storage, viewport={"width": 1500, "height": 950})
        page = await ctx.new_page()
        try:
            await page.goto(XHS_MANAGE_URL, wait_until="domcontentloaded", timeout=90000)
            await page.wait_for_timeout(12000)
            cards = await page.evaluate(XHS_JS)
        finally:
            await ctx.close()
            await b.close()

    for c in cards:
        if key and key in _norm(c["text"]):
            m = re.search(r'"noteId"\s*:\s*"([0-9a-f]{12,32})"', c.get("impression") or "")
            when = re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", c["text"])
            return {"found": bool(m), "work_id": m.group(1) if m else "",
                    "when": when.group(0) if when else "",
                    "state": "", "scheduled": False,
                    "reason": "ok" if m else "卡片命中但没解析到 noteId",
                    "desc": c["text"][:80]}
    return {"found": False, "work_id": "", "when": "", "state": "", "scheduled": False,
            "reason": f"笔记管理前 30 条里没有含「{key}」的笔记", "desc": ""}


def lookup(platform: str, title: str, account: str = "main") -> dict:
    if platform == "douyin":
        return asyncio.run(_lookup_douyin(title, account))
    if platform == "xiaohongshu":
        return asyncio.run(_lookup_xhs(title, account))
    raise PlatformError(f"{platform} 的反查请用 guanghe_lookup")
