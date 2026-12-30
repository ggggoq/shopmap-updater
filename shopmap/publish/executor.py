"""三平台发布执行器（光合 / 抖音 / 小红书）—— 行级编排。

从原 publish_executor/executor.py 搬过来的**发布**部分，去掉了监听循环：
现在由 GUI 的「③ 发布执行」页签直接点名执行，不再依赖表格里的「待发布」状态
和一个后台轮询进程。

各平台的实现：
    光合   mpau tmall upload-video（淘宝光合创作者中心）
    抖音   **抖店后台「挂车短视频」**（doudian_hangche），关联商品走「选择商品 + 小黄车标题」；
           mpau 创作者中心那条线（--product-link）保留但不用，因为创作者中心页面没有商品入口。
    小红书 mpau xiaohongshu upload-video（无 --dry-run，首发要扫码验证身份）

安全默认值：
- mode="dry-run" 不真实发布；mode="publish" 必须同时 confirm_public=True。
- **小红书没有 dry-run**：mpau 的 xiaohongshu upload-video 没有 --dry-run 参数，
  "不点发布"是靠 XHS_MANUAL_PUBLISH=1 让上传器停在填完表那一步（窗口照样弹出来等人）。
- 一行里三个平台互不影响：一个失败不阻断另外两个。
- 商品ID **只从「商品对应表」查**，查不到就拒绝发布（绝不猜）。
"""
from __future__ import annotations

import hashlib
import re
import threading
import traceback
import subprocess
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..map_client import FIX_HINT as MAP_FIX_HINT
from ..dws_client import DwsNetworkError
from .. import dws_client
from .. import media_probe
from .. import runlog
from ..map_client import goods_id_for as map_goods_id
from ..settings import DISABLED_PLATFORMS, DISABLED_REASON, log_dir
from . import rowstore as dws
from .guanghe_lookup import lookup_by_title
from .mpau_runner import has_pre_submit_failure_evidence, run_publish
from .platforms import (AI_FLAG_NEED, AI_FLAG_NO, PLATFORM_ORDER, PLATFORMS,
                        PlatformError, build_args as build_platform_args,
                        declaration_for, declaration_label, lookup as platform_lookup)

TZ8 = timezone(timedelta(hours=8))
LOG_DIR = log_dir()

# 哪些平台必须走「商品对应表」查商品（宁可不发也不猜）：
#   光合   挂淘宝商品 → 必须用表里的淘宝商品ID
#   抖音   抖店挂车  → 必须用表里的抖音商品ID
#   小红书 平台本身没有挂商品入口（要"好物推荐"权限，当前账号未开通），
#           没有可错挂的对象，所以不拦（拦了只是白拦，不增加正确性）。
REQUIRE_MAP = {"tmall": True, "douyin": True, "xiaohongshu": False}

# 闸2（可选，默认关）：发布前用抖店实时数据回验商品ID 还在、货号仍对得上。
# 默认关闭是因为它要开浏览器搜商品（约 20 秒），日常批量发布时先靠闸1（对应表）就够。
VERIFY_SHOP = False

# 款号（货号）列：主表里可能叫「商品货号」，也可能叫「款号」（两个都试，取先有值的）
KUANHAO_KEYS = ("商品货号", "款号")
# 视频文件名里的款号形如 YF95452332 (2).mp4 → YF95452332
_KH_IN_NAME = re.compile(r"^([A-Z]{1,3}\d{6,9})")

# 抖店「定时发布」的平台限制：支持未来 2 小时-14 天
DOUDIAN_MIN_AHEAD = timedelta(hours=2)
DOUDIAN_MAX_AHEAD = timedelta(days=14)


def _now_str() -> str:
    return datetime.now(TZ8).strftime("%Y-%m-%d %H:%M")


def _cell(row: dict, field_id: str) -> str:
    """按 fieldId 取单元格文本（新加的平台列没进 MAIN_FIELD，不能走 row_value）。"""
    return dws._cell_to_text((row.get("cells") or {}).get(field_id)).strip()


ACCOUNT_FIELD_KEY = {
    "tmall": "光合账号",
    "douyin": "抖音账号",
    "xiaohongshu": "小红书账号",
}


def account_for(row: dict, platform: str) -> str:
    """该行在某个平台上用哪个 mpau 账号。

    列里填的是 mpau 的 --account 参数（对应 cookies/<platform>_<账号名>.json），
    留空则用 main。账号名可以含中文（如「馋嘴狗品质童装」）。
    """
    key = ACCOUNT_FIELD_KEY.get(platform)
    if not key:
        return "main"
    return (dws.row_value(row, key) or "").strip() or "main"


def ai_flag(row: dict, platform: str) -> str:
    """该行在某个平台上「是否声明 AI 生成」。

    读表里新建的「<平台>-AI标注」单选列（需要标注 / 无需标注）。
    留空 = 按「需要标注」处理：平台规则是漏标会被罚（扣健康分→限挂车→冻结带货收益），
    而主动标注平台明确说不掉流量，所以默认偏严。
    """
    pf = PLATFORMS[platform]
    fid = pf.get("decl_field")
    if not fid:
        return AI_FLAG_NEED
    raw = _cell(row, fid)
    if raw in (AI_FLAG_NEED, AI_FLAG_NO):
        return raw
    return AI_FLAG_NEED


def kuanhao_of(row: dict) -> str:
    """这一行的款号（货号）。

    主表里这一列叫「商品货号」（也可能是「款号」，两个都试）。
    这是商品对应表的**查询键**，没有它就没法定位商品 → 拒绝发布。
    """
    for key in KUANHAO_KEYS:
        try:
            v = (dws.row_value(row, key) or "").strip()
        except Exception:
            v = ""
        if v:
            return v
    return ""


def kuanhao_hint(video: str) -> str:
    """从视频文件名里猜款号，仅用于给出可执行的提示（不用于发布）。

    实测素材命名统一是「款号 (序号).mp4」，所以这个提示基本不会猜错；
    但它**只写进错误提示**，程序绝不拿它去查表或发布。
    """
    if not video:
        return ""
    m = _KH_IN_NAME.match(Path(video).stem.strip().upper())
    return m.group(1) if m else ""


def plan_for(row: dict, platform: str, *, ignore_status: bool = False) -> dict:
    """把一行记录针对某个平台翻译成执行计划。"""
    pf = PLATFORMS[platform]
    rid = row.get("recordId", "")
    status = _cell(row, pf["status"]) or "未开始"
    title = dws.row_value(row, "标题").strip()
    video = dws.row_value(row, "视频路径").strip()

    flag = ai_flag(row, platform)
    plan = {
        "recordId": rid, "平台": pf["label"], "状态": status,
        "排序": dws.row_value(row, "排序"), "标题": title, "视频": video,
        "AI标注": flag, "声明": declaration_label(platform, flag),
        "action": "skip", "reason": "",
    }

    # ---- 封禁的平台：一律不发 ----
    # 这是**唯一的入口闸**，GUI / 命令行 / 旧的监听器都走这里，
    # 所以「点了发布不发小红书」是硬保证，不是靠界面藏起来。
    # 注意：不设 blocker → 不会往表的「小红书-发布状态」列写任何东西，
    # 那一列留给人工发布时自己维护。
    if platform in DISABLED_PLATFORMS:
        plan["reason"] = DISABLED_REASON.get(platform, f"{pf['label']} 已封禁，程序不发布")
        return plan

    if not ignore_status and status != "待发布":
        plan["reason"] = f"{pf['label']}状态是「{status}」，不是「待发布」，跳过"
        return plan
    if _cell(row, pf["workid"]):
        plan["reason"] = (f"该行已有{pf['label']}作品id={_cell(row, pf['workid'])}，判定已发布过，"
                          f"拒绝重复发布；确要重发请先清空该列并把状态改回待发布")
        return plan
    if _has_pending_marker(row, platform):
        if platform == "douyin":
            plan["reason"] = "上一轮抖音正在提交或待核对，请到抖店视频管理核对原记录，不重复发布。"
        else:
            plan["reason"] = "上一轮光合正在提交或待核对，请核对原记录，不重复发布。"
        return plan
    if not video:
        plan["reason"] = "视频绝对路径为空"
        return plan
    if not title:
        plan["reason"] = "标题为空——先在表里「点击生成」"
        return plan

    from ..material_importer import is_invalid_ai_text
    desc = dws.row_value(row, "正文")
    tags = dws.row_value(row, "话题").strip()
    if any(is_invalid_ai_text(v) for v in (title, desc, tags)):
        plan["reason"] = "标题/正文/话题是 AI 缺图报错文本，请先补传主图并重新生成文案"
        return plan

    plan["note"] = ""
    if desc and ("#" in desc or "＃" in desc) and tags:
        plan["note"] = "正文已自带 # 话题，将忽略话题列，避免重复堆两套"

    # ---- 商品来源：只认「商品对应表」 ----
    # 表里没有这个款号 → 拒绝发布（绝不猜、绝不用主表里手填的商品列）。
    if REQUIRE_MAP.get(platform):
        kh = kuanhao_of(row)
        plan["款号"] = kh
        if not kh:
            hint = kuanhao_hint(video)
            plan["action"] = "skip"
            plan["blocker"] = True
            plan["reason"] = (f"{MAP_FIX_HINT} 该行没填「商品货号」，无法在商品对应表里定位商品，拒绝发布"
                              + (f"；视频文件名看起来是款号 {hint}，把它填进「商品货号」列即可"
                                 if hint else ""))
            return plan
        gid = map_goods_id(kh, platform)
        if not gid.get("ok"):
            plan["action"] = "skip"
            plan["blocker"] = True
            plan["reason"] = f"{MAP_FIX_HINT} {gid.get('reason')}"
            return plan
        plan["商品"] = gid.get("entry") or {}
        plan["商品ID"] = gid.get("id") or ""
        plan["商品来源"] = f"商品对应表：{gid.get('reason')}"
    else:
        plan["款号"] = kuanhao_of(row)
        plan["商品来源"] = "该平台不挂商品，商品对应表对它不生效"

    # 抖店挂车必填小黄车标题（≤12 字），缺了页面上根本不让发。
    # 提前拦下来，而不是等发布器跑到一半才报「选了商品就必须有小黄车标题」。
    if platform == "douyin":
        xhc = (dws.row_value(row, "抖音小黄车标题") or "").strip() \
            or ((plan.get("商品") or {}).get("小黄车标题") or "").strip()
        plan["小黄车标题"] = xhc
        if not xhc:
            plan["action"] = "skip"
            plan["blocker"] = True
            plan["reason"] = (f"{MAP_FIX_HINT} 抖店挂车必须有小黄车标题（≤12字），"
                              f"但主表的「抖音小黄车标题」列是空的；"
                              f"在主表这一行填上才能发抖音")

    if not plan.get("blocker"):
        plan["action"] = "run"
    return plan


def _doudian_publish_time(row: dict) -> str:
    """表里的「定时发布」换算成抖店要的发布时间；空 = 立即发布。

    抖店限制：只支持未来 2 小时-14 天内（页面原文「支持未来2小时-14天内的定时发布」）。
    """
    raw = (dws.row_value(row, "定时发布") or "").strip()
    if not raw:
        return "立即"
    text = raw.replace("T", " ")[:16]
    try:
        when = datetime.strptime(text, "%Y-%m-%d %H:%M")
    except ValueError as exc:
        raise PlatformError(f"「定时发布」格式无法解析：{raw!r}") from exc
    delta = when - datetime.now(TZ8).replace(tzinfo=None)
    if delta < DOUDIAN_MIN_AHEAD:
        raise PlatformError(f"抖店定时发布要求未来 2 小时以上，{text} 太近（现在 {datetime.now(TZ8):%Y-%m-%d %H:%M}）")
    if delta > DOUDIAN_MAX_AHEAD:
        raise PlatformError(f"抖店定时发布最多 14 天，{text} 太远")
    return text


# 发布失败时，从日志里挑出「和商品有关」的关键句。
# goods_issue=True 表示"对应表里那个商品ID 在平台侧用不了"，
# 这种情况的修复动作就是更新商品对应表 → 表格里标【请更新商品对应表】。
_DOUYIN_GOODS_MARKERS = ("筛选后没有商品卡片", "没找到商品勾选控件", "商品编号可能不存在")
_VERIFY_HINT = "光合提交结果待核对："
_SUBMIT_MARK = "光合提交起点 "
_DOUYIN_VERIFY_HINT = "抖音提交结果待核对："
_DOUYIN_SUBMIT_MARK = "抖音提交起点 "


def verification_identity(row):
    values = [account_for(row, "tmall"), dws.row_value(row, "标题"),
              dws._cmp_key(dws.row_value(row, "定时发布")), dws.row_value(row, "视频路径")]
    return hashlib.sha256("\0".join(values).encode()).hexdigest()[:16]


def pending_note(marker, reason, *, auto_recheck: bool = True):
    tail = "每半小时自动复查，不重发。" if auto_recheck else "不再自动复查，请人工核对原记录，不重发。"
    return f"{_VERIFY_HINT}{marker}；最近核对 {_now_str()}：{reason}；{tail}"


def douyin_pending_note(marker: str, reason: str) -> str:
    return (
        f"{_DOUYIN_VERIFY_HINT}{marker}；最近核对 {_now_str()}：{reason}；"
        "请到抖店「短视频运营→视频管理」人工核对，切勿重发。"
    )


def _has_pending_marker(row: dict, platform: str) -> bool:
    if platform not in ("tmall", "douyin"):
        return False
    pf = PLATFORMS[platform]
    status = _cell(row, pf["status"])
    fail = _cell(row, pf["fail"])
    if platform == "tmall":
        return bool(
            (status == "需人工处理" and fail.startswith(_VERIFY_HINT))
            or (status == "发布中" and fail.startswith(_SUBMIT_MARK))
        )
    return bool(
        (status == "需人工处理" and fail.startswith(_DOUYIN_VERIFY_HINT))
        or (status == "发布中" and fail.startswith(_DOUYIN_SUBMIT_MARK))
    )


def _extract_marker(row: dict, platform: str, fallback: str = "") -> str:
    pf = PLATFORMS[platform]
    fail = _cell(row, pf["fail"])
    mark = _DOUYIN_SUBMIT_MARK if platform == "douyin" else _SUBMIT_MARK
    m = re.search(
        re.escape(mark) + r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} \[[0-9a-f]{16}\](?: #[0-9a-f]{8})?",
        fail,
    )
    if m:
        return m.group(0)
    if fail.startswith(mark):
        return fail.split("；", 1)[0].strip()
    return fallback or f"{mark}{_now_str()} [{verification_identity(row)}] #{uuid.uuid4().hex[:8]}"


def _sync_row_cells(row: dict, platform: str, status: str, *, work_id: str = "", note: str = "",
                    link: dict | None = None) -> dict:
    pf = PLATFORMS[platform]
    cells = {pf["status"]: status, pf["fail"]: note[:900]}
    if work_id:
        cells[pf["workid"]] = work_id
    if link and pf.get("link"):
        cells[pf["link"]] = link
    row.setdefault("cells", {}).update(cells)
    return cells


def confirmed_tmall(row, hit, commit):
    audit = getattr(hit, "audit_status", "")
    rejected = any(word in audit for word in ("不通过", "未通过", "违规", "驳回"))
    note = f"光合作品已确认；{audit}。不要重发。" if rejected else ""
    if commit:
        status = "需人工处理" if rejected else "成功"
        if "公域审核不通过" in audit or "公域审核未通过" in audit:
            status = "公域审核不通过"
        link = ("https://creator.guanghe.taobao.com/page/unify/contentDetail"
                f"?contentId={hit.work_id}&tab=2&mode=0&contentType=video&source=guanghe")
        write_platform(row, "tmall", status, work_id=hit.work_id,
                       note=note, link={"text": "光合数据页", "link": link})
    return note
# mpau 的 cookie 失效提示。光合的会话令牌实测只活几天，过期后 mpau 只说这一句，
# 不翻译成人话的话，用户会去查视频/编码，方向完全错。


def _log_fail_detail(log_path, markers) -> dict:
    """读发布日志尾部，挑出关键失败句。返回 {'text':..., 'goods_issue':bool}"""
    try:
        p = Path(str(log_path))
        if not p.is_file():
            return {"text": "", "goods_issue": False}
        raw = p.read_text(encoding="utf-8", errors="replace")
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        tail = lines[-60:]
        errs = [ln for ln in tail if ln.startswith("❌")]
        text = errs[0] if errs else ""
        goods_issue = any(m in ln for ln in tail for m in markers)
        return {"text": text[:220], "goods_issue": goods_issue}
    except Exception:
        return {"text": "", "goods_issue": False}


_TMALL_NET_RE = re.compile(
    r"TMALL_NETWORK_ERROR|"
    r"net::ERR_(?:CONNECTION(?:_[A-Z0-9_]+)?|TIMED_OUT|NAME_NOT_RESOLVED|NETWORK_CHANGED|SOCKET_NOT_CONNECTED|PROXY_[A-Z0-9_]+|TUNNEL_[A-Z0-9_]+)|"
    r"ERR_(?:TIMED_OUT|CONNECTION_[A-Z0-9_]+|NAME_NOT_RESOLVED|PROXY_[A-Z0-9_]+|TUNNEL_[A-Z0-9_]+)|"
    r"Page\.goto:\s*Timeout|Timeout\s+\d+ms\s+exceeded|无法连接光合页面|"
    r"(?:打开|访问|加载)[^\r\n]{0,20}(?:超时|失败)",
    re.I,
)
_TMALL_COOKIE_NET_RE = re.compile(
    r"cookie\s*校验时出错[^\r\n]{0,120}(?:Timeout|超时|ERR_|断开|连接失败|无法连接|timed?\s*out|refused|reset|proxy)",
    re.I,
)
_TMALL_LOGIN_RE = re.compile(
    r"cookie is missing or expired|cookie文件已失效|光合登录已失效|登录已失效|跳转登录页|请重新登录|请先登录",
    re.I,
)
_TMALL_HARD_LOGIN_RE = re.compile(
    r"跳转登录页|请重新登录|请先登录|光合登录已失效|登录已失效",
    re.I,
)
_TMALL_TERMINAL_LINE_RE = re.compile(
    r"(UPLOAD_FAILED|TMALL_NETWORK_ERROR)[:：][ \t]*([^\r\n]*)",
    re.I,
)

_ACTIVE_PUBLISH_LOCK = threading.Lock()
_ACTIVE_PUBLISH_COUNT = 0


def is_publishing() -> bool:
    """前台是否正在执行发布任务（供后台光合自动复查主动让路）。"""
    with _ACTIVE_PUBLISH_LOCK:
        return _ACTIVE_PUBLISH_COUNT > 0


@contextmanager
def _publishing_scope():
    global _ACTIVE_PUBLISH_COUNT
    with _ACTIVE_PUBLISH_LOCK:
        _ACTIVE_PUBLISH_COUNT += 1
    try:
        yield
    finally:
        with _ACTIVE_PUBLISH_LOCK:
            _ACTIVE_PUBLISH_COUNT = max(0, _ACTIVE_PUBLISH_COUNT - 1)


def _short_pause_reason(text: str, limit: int = 80) -> str:
    """去掉冗长日志/截图路径并压平空白，输出 <= 80 字的精炼暂停首因摘要。"""
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    cleaned = re.split(r"｜(?:日志|截图)[：:]", cleaned, maxsplit=1)[0].strip()
    return cleaned[:limit]


def _classify_pause_kind(text: str, *, is_network_exc: bool = False) -> str:
    if is_network_exc:
        return "network"
    raw = str(text or "")
    # 独立明确登录失效（光合登录已失效 / 登录已失效 / 跳转登录页 / 请重新登录 / 登录校验未通过）
    # 严禁被历史 cookie 校验网络超时压制
    if _TMALL_HARD_LOGIN_RE.search(raw) or "登录校验未通过" in raw:
        return "login"
    if _TMALL_NET_RE.search(raw) or "两次连接光合" in raw or "无法连接光合" in raw:
        return "network"
    if _TMALL_LOGIN_RE.search(raw):
        return "login"
    return ""


def _tmall_failure_detail(result, account) -> tuple[str, bool, str, str]:
    """解析光合发布失败日志，返回 (完整备注, pause_account, pause_kind, pause_reason)。"""
    try:
        text = Path(result["log"]).read_text(encoding="utf-8", errors="replace")
    except (OSError, TypeError, KeyError):
        text = ""
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    if result.get("exit") == 5 or result.get("blocked_exit5"):
        reason = (
            "mpau 退出码 5（疑似被安全软件如 360 主动防御/沙箱拦截子进程，"
            "请完全退出软件后手动重开，或将安装目录加入安全软件信任区）"
        )
        return f"{reason}｜日志：{result.get('log') or '无'}", False, "", ""

    upload_errors = re.findall(r"UPLOAD_FAILED[:：]\s*([^\r\n]+)", text)
    terminal_matches = list(_TMALL_TERMINAL_LINE_RE.finditer(text))
    last_term = terminal_matches[-1] if terminal_matches else None
    last_term_tag = last_term.group(1).upper() if last_term else ""
    last_term_body = last_term.group(2).strip() if last_term else ""

    if upload_errors:
        cause = upload_errors[-1].strip()
    else:
        errors = re.findall(r"^(?:[\w.]*Error|Exception)[:：]\s*([^\r\n]+)", text, re.M)
        cause = errors[-1].strip() if errors else ""
    cause_is_net = bool(_TMALL_NET_RE.search(cause))
    cause_is_cookie = bool(_TMALL_LOGIN_RE.search(cause))
    non_empty_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    tail_text = "\n".join(non_empty_lines[-10:])
    cookie_check_net_err = bool(
        "cookie 校验时出错" in text
        and (_TMALL_COOKIE_NET_RE.search(text) or _TMALL_NET_RE.search(text))
    )
    tail_hard_login = bool(_TMALL_HARD_LOGIN_RE.search(tail_text))
    has_hard_login = bool(_TMALL_HARD_LOGIN_RE.search(text))
    pause = False
    pause_kind = ""

    if last_term is not None:
        # 独立按最后一条明确终态行裁决（TMALL_NETWORK_ERROR / UPLOAD_FAILED），
        # 严禁被前文历史相反信号反向覆盖：
        last_term_is_net = (
            last_term_tag == "TMALL_NETWORK_ERROR"
            or last_term_body.upper().startswith("TMALL_NETWORK_ERROR")
            or bool(_TMALL_NET_RE.search(last_term_body))
        )
        if last_term_is_net:
            reason = "无法连接光合页面，请先在这台电脑的浏览器打开光合创作者中心，检查网络。"
            pause = True
            pause_kind = "network"
        elif _TMALL_HARD_LOGIN_RE.search(last_term_body):
            reason = f"光合账号「{account}」的登录校验未通过。确认网络正常后，请在新电脑为同一账号扫码登录。"
            pause = True
            pause_kind = "login"
        elif _TMALL_LOGIN_RE.search(last_term_body):
            prefix_before_term = text[:last_term.start()]
            last_cookie_err_pos = prefix_before_term.rfind("cookie 校验时出错")
            after_cookie_err = prefix_before_term[last_cookie_err_pos:] if last_cookie_err_pos >= 0 else ""
            if cookie_check_net_err and last_cookie_err_pos >= 0 and not _TMALL_HARD_LOGIN_RE.search(after_cookie_err):
                reason = "无法连接光合页面，请先在这台电脑的浏览器打开光合创作者中心，检查网络。"
                pause = True
                pause_kind = "network"
            else:
                reason = f"光合账号「{account}」的登录校验未通过。确认网络正常后，请在新电脑为同一账号扫码登录。"
                pause = True
                pause_kind = "login"
        else:
            if "在本店商品库中搜索不到" in last_term_body:
                reason = f"{MAP_FIX_HINT} {last_term_body[:240]}"
            else:
                reason = last_term_body[:240] or cause[:240] or f"mpau 退出码 {result['exit']}，未获得明确原因"
    elif tail_hard_login and "cookie 校验时出错" not in tail_text:
        reason = f"光合账号「{account}」的登录校验未通过。确认网络正常后，请在新电脑为同一账号扫码登录。"
        pause = True
        pause_kind = "login"
    elif cause_is_net:
        reason = "无法连接光合页面，请先在这台电脑的浏览器打开光合创作者中心，检查网络。"
        pause = True
        pause_kind = "network"
    elif (cause_is_cookie or has_hard_login) and not cookie_check_net_err:
        reason = f"光合账号「{account}」的登录校验未通过。确认网络正常后，请在新电脑为同一账号扫码登录。"
        pause = True
        pause_kind = "login"
    elif cookie_check_net_err:
        reason = "无法连接光合页面，请先在这台电脑的浏览器打开光合创作者中心，检查网络。"
        pause = True
        pause_kind = "network"
    elif _TMALL_LOGIN_RE.search(text) and "cookie 校验时出错" not in text:
        reason = f"光合账号「{account}」的登录校验未通过。确认网络正常后，请在新电脑为同一账号扫码登录。"
        pause = True
        pause_kind = "login"
    elif _TMALL_NET_RE.search(text):
        reason = "无法连接光合页面，请先在这台电脑的浏览器打开光合创作者中心，检查网络。"
        pause = True
        pause_kind = "network"
    elif _TMALL_LOGIN_RE.search(text):
        reason = f"光合账号「{account}」的登录校验未通过。确认网络正常后，请在新电脑为同一账号扫码登录。"
        pause = True
        pause_kind = "login"
    elif "在本店商品库中搜索不到" in cause:
        reason = f"{MAP_FIX_HINT} {cause[:240]}"
    else:
        reason = cause[:240] or f"mpau 退出码 {result['exit']}，未获得明确原因"
    short_reason = _short_pause_reason(reason) if pause else ""
    if result.get("screenshot"):
        reason += f"｜截图：{result['screenshot']}"
    return f"{reason}｜日志：{result.get('log') or '无'}", pause, pause_kind, short_reason


def _tmall_failure(result, account):
    """日志里的普通商品 ID 和 /tmp 路径都不是失败原因。"""
    note, pause, _pause_kind, _short_reason = _tmall_failure_detail(result, account)
    return note, pause


def _execute_douyin_doudian(row: dict, plan: dict, *, dry_run: bool, commit: bool,
                            marker: str = "") -> dict:
    """抖音这一路走抖店后台「挂车短视频」，关联商品＝选择商品 + 小黄车标题。

    硬约束：商品ID 必须来自「商品对应表」且校验通过，否则一律拒绝发布；
    失败时表格「失败原因」列会标【请更新商品对应表】。
    """
    from . import doudian_hangche
    from .platforms import ensure_douyin_copy

    rid = row["recordId"]
    pf = PLATFORMS["douyin"]
    dy_marker = marker or f"{_DOUYIN_SUBMIT_MARK}{_now_str()} [{verification_identity(row)}]"

    # 商品ID 只认「商品对应表」——plan_for 已经校验过，查不到根本走不到这里。
    goods_id = (plan.get("商品ID") or "").strip()
    if not goods_id:
        raise PlatformError(f"{MAP_FIX_HINT} 商品对应表没给出抖音商品ID，拒绝发布")
    # 小黄车标题：优先主表「抖音小黄车标题」，其次对应表里的「小黄车标题」
    entry = plan.get("商品") or {}
    xhc_title = (dws.row_value(row, "抖音小黄车标题") or "").strip() \
        or (entry.get("小黄车标题") or "").strip()
    if not xhc_title:
        raise PlatformError(
            f"{MAP_FIX_HINT} 抖店挂车必须有小黄车标题（≤12字），但主表的「抖音小黄车标题」列"
            f"和商品对应表里款号 {plan.get('款号') or '-'} 都没有填；"
            f"请在主表这一行填上小黄车标题（≤12字）")

    # 闸2（可选，默认关）：发前用抖店实时数据回验这个商品ID 还在、货号仍对得上。
    if VERIFY_SHOP:
        from .goods_resolver import resolve_by_name_and_no
        kw = (entry.get("商品标题") or "").strip() or (dws.row_value(row, "商品名称") or "").strip()
        kh = plan.get("款号") or ""
        if not kw or not kh:
            raise PlatformError(f"{MAP_FIX_HINT} 回验需要商品标题与款号，对应表里没给全")
        hit = resolve_by_name_and_no(kw, kh)
        if not hit.get("ok"):
            raise PlatformError(f"{MAP_FIX_HINT} 抖店实时回验未通过：{hit.get('reason')}")
        if hit.get("id") != goods_id:
            raise PlatformError(f"{MAP_FIX_HINT} 抖店实时回验得到的商品ID({hit.get('id')}) "
                                f"与对应表里的({goods_id}) 不一致，拒绝发布")
        print(f"[{rid}][抖音] 闸2 回验通过：抖店实时命中 {goods_id}")
    desc = dws.row_value(row, "正文") or ""
    tags = (dws.row_value(row, "话题") or "").strip()
    if desc and ("#" in desc or "＃" in desc):
        tags = ""
    body = desc
    if tags:
        body += "".join(f" #{t.strip()}" for t in re.split(r"[,，]", tags) if t.strip())
    if len(body) > 1000:
        raise PlatformError(f"作品描述+话题 {len(body)} 字，超过抖店上限 1000 字")
    if goods_id and not re.fullmatch(r"\d{15,20}", goods_id):
        raise PlatformError(f"「抖音-商品编号」应是 15~20 位纯数字，实际 {goods_id!r}")

    ptime = _doudian_publish_time(row)
    vfile = ensure_douyin_copy(Path(plan["视频"]), "douyin")
    # 抖店的自主声明是 6 选 1：statement="ai" → 「内容由AI生成」，"none" → 「无需添加自主声明」。
    statement = "none" if plan.get("AI标注") == AI_FLAG_NO else "ai"
    print(f"[{rid}][抖音] 自主声明={plan.get('声明')}")
    print(f"[{rid}][抖音] 抖店挂车：商品={goods_id or '（非挂车）'} 小黄车标题={xhc_title or '-'} "
          f"发布时间={ptime} 视频={vfile.name}")

    commit_started = False
    if not dry_run:
        _sync_row_cells(row, "douyin", "发布中", note=dy_marker)
        commit_started = True

    try:
        res = doudian_hangche.publish_sync(
            video=str(vfile),
            goods_id=goods_id,
            xhc_title=xhc_title,
            title=plan["标题"],
            desc=body,
            publish=not dry_run,
            publish_time=ptime,
            statement=statement,
            search_words=[],
        )
    except Exception as exc:  # noqa: BLE001
        if commit_started:
            err_note = douyin_pending_note(dy_marker, f"抖店发布器异常中断（{type(exc).__name__}: {exc}）"[:320])
            _sync_row_cells(row, "douyin", "需人工处理", note=err_note)
            if commit:
                write_platform(row, "douyin", "需人工处理", note=err_note, submit_attempted=True)
            print(f"[{rid}][抖音] 提交阶段异常（保留防重标记转待核对）：{exc}")
            return {
                **plan, "ok": False, "error": err_note, "display_status": "待核对",
                "submit_attempted": True, "pause_account": False, "pause_kind": "", "pause_reason": "",
            }
        raise

    if not res.get("ok"):
        submit_attempted = bool(res.get("submit_attempted", False))
        error_kind = str(res.get("error_kind") or "").strip().lower()
        res_detail = str(res.get("detail") or "").strip()
        reason = f"抖店发布器返回码 {res.get('rc')}，日志 {res.get('log')}"
        detail = _log_fail_detail(res.get("log"), _DOUYIN_GOODS_MARKERS)
        if detail.get("goods_issue"):
            reason = f"{MAP_FIX_HINT} {reason}｜{detail.get('text')}"
        elif detail.get("text"):
            reason = f"{reason}｜{detail.get('text')}"
        elif res_detail:
            reason = f"{reason}｜{res_detail}"

        if submit_attempted and not dry_run:
            note = douyin_pending_note(dy_marker, f"抖店已尝试点击发布后异常：{reason[:320]}")
            _sync_row_cells(row, "douyin", "需人工处理", note=note)
            if commit:
                write_platform(row, "douyin", "需人工处理", note=note, submit_attempted=True)
            print(f"[{rid}][抖音] 已尝试提交后异常（待核对，不重试）：{note}")
            return {
                **plan,
                "ok": False,
                "error": note,
                "log": res.get("log"),
                "display_status": "待核对",
                "submit_attempted": True,
                "pause_account": False,
                "pause_kind": "",
                "pause_reason": "",
            }

        pause_account = False
        pause_kind = ""
        pause_reason = ""
        if error_kind == "login":
            pause_account = True
            pause_kind = "login"
            pause_reason = _short_pause_reason(res_detail or "抖店登录已失效，请重新扫码登录")
        elif (not submit_attempted) and error_kind == "network":
            pause_account = True
            pause_kind = "network"
            pause_reason = _short_pause_reason(res_detail or "无法连接抖店页面，请检查网络")

        if commit:
            write_platform(
                row, "douyin", "失败",
                note=("[dry-run] " if dry_run else "") + reason,
                submit_attempted=False,
                expected_mark=dy_marker if not dry_run else "",
            )
        print(f"[{rid}][抖音] 失败：{reason}")
        return {
            **plan,
            "ok": False,
            "error": reason,
            "log": res.get("log"),
            "display_status": "失败",
            "submit_attempted": False,
            "pause_account": pause_account,
            "pause_kind": pause_kind,
            "pause_reason": pause_reason,
        }

    if dry_run:
        if commit:
            write_platform(row, "douyin", "需人工处理",
                           note="dry-run 成功：抖店表单已填好（含商品与小黄车标题），未点发布，"
                                "不消耗挂车额度。要真发请重新执行")
        print(f"[{rid}][抖音] dry-run 成功（未提交、不消耗挂车额度）")
        return {**plan, "ok": True, "dry_run": True, "log": res.get("log")}

    # 真发后必须独立核实；抖店是店铺账号，未必等于 mpau 的抖音账号
    try:
        hit = platform_lookup("douyin", plan["标题"], account_for(row, "douyin"))
    except Exception as exc:  # noqa: BLE001
        hit = {"found": False, "reason": f"抖音反查异常（{type(exc).__name__}: {exc}）"}
    if hit.get("found"):
        if commit:
            write_platform(row, "douyin", "成功", work_id=hit.get("work_id", ""), note="", submit_attempted=True)
        print(f"[{rid}][抖音] 反查命中：作品id={hit.get('work_id')} 时间={hit.get('when')}")
        return {**plan, "ok": True, "verify": hit, "work_id": hit.get("work_id", "")}

    note = douyin_pending_note(
        dy_marker,
        "抖店已点发布，但抖音创作者后台没匹配到该作品"
        f"（{hit.get('reason') or '店铺账号与 mpau 抖音账号可能不是同一个'}）",
    )
    _sync_row_cells(row, "douyin", "需人工处理", note=note)
    if commit:
        write_platform(row, "douyin", "需人工处理", note=note, submit_attempted=True)
    print(f"[{rid}][抖音] 反查不命中：{hit.get('reason')}（状态置「需人工处理」）")
    return {
        **plan,
        "ok": False,
        "verify": hit,
        "error": note,
        "display_status": "待核对",
        "submit_attempted": True,
        "pause_account": False,
        "pause_kind": "",
        "pause_reason": "",
    }


class PlatformWriteError(RuntimeError):
    def __init__(self, message, status, work_id, platform: str = "tmall", *,
                 record_id: str = "", cells: dict | None = None,
                 submit_attempted: bool | None = None, prewrite_state: str = "",
                 expected_mark: str = ""):
        super().__init__(message)
        self.status = status
        self.work_id = work_id
        self.platform = platform
        self.record_id = str(record_id or "")
        self.cells = dict(cells) if isinstance(cells, dict) else None
        self.submit_attempted = submit_attempted
        self.prewrite_state = str(prewrite_state or "")
        self.expected_mark = str(expected_mark or "")


# 保持向后兼容（测试与外部模块仍可引用 TmallWriteError）
TmallWriteError = PlatformWriteError


def write_platform(row: dict, platform: str, status: str, *, work_id: str = "", note: str = "",
                   link: dict | None = None, submit_attempted: bool | None = None,
                   expected_mark: str = "") -> None:
    pf = PLATFORMS[platform]
    cells = {pf["status"]: status, pf["fail"]: note[:900]}
    if work_id:
        cells[pf["workid"]] = work_id
    if link and pf.get("link"):
        cells[pf["link"]] = link
    prev_cells = dict(row.get("cells") or {})
    is_pre_submit_write = bool(
        (not work_id)
        and status == "发布中"
        and (not note.startswith(_VERIFY_HINT))
        and (not note.startswith(_DOUYIN_VERIFY_HINT))
    )
    # 防重保护态（已有作品 ID / 提交起点 / 待核对）：无论钉钉网络写回最终成功还是失败，
    # 立即先同步本地内存 row，保证同一进程内再调 plan_for(ignore_status=True) 必命中防重拦截。
    is_guard_state = bool(
        work_id
        or note.startswith(_VERIFY_HINT)
        or note.startswith(_DOUYIN_VERIFY_HINT)
        or (status == "发布中" and (note.startswith(_SUBMIT_MARK) or note.startswith(_DOUYIN_SUBMIT_MARK)))
    )
    if is_guard_state:
        row.setdefault("cells", {}).update(cells)
    try:
        result = dws.write_cells(row["recordId"], cells, allow_write=True)
        if isinstance(result, dict) and result.get("skipped"):
            skipped_set = {str(x) for x in (result.get("skipped") or ())}
            critical_fids = {pf["status"], pf["fail"]}
            if work_id:
                critical_fids.add(pf["workid"])
            if platform == "tmall" or (skipped_set & critical_fids):
                raise RuntimeError(f"钉钉表缺少写回字段：{result['skipped']}")
    except Exception as exc:
        # 写请求断线不代表服务端没写；仅对已经拿到作品 ID 的终态做只读确认。
        if work_id and isinstance(exc, (DwsNetworkError, subprocess.TimeoutExpired)):
            try:
                for record in dws_client.read_records([row["recordId"]], list(cells)):
                    actual = record.get("cells") or {}
                    if (record.get("recordId") == row["recordId"]
                            and _cell(record, pf["workid"]) == work_id
                            and (not link or isinstance(actual.get(pf["link"]), dict)
                                 and actual[pf["link"]].get("link") == link["link"])
                            and all(dws._cmp_key(actual.get(fid)) == dws._cmp_key(value)
                                    for fid, value in cells.items())):
                        return
            except Exception:
                pass
        # 发布前预写「发布中」失败：严格三态核查（persisted / confirmed_absent / unknown），
        # 仅当读回确认该行真实存在且既无 work_id 又无任何保护态时才回滚本地内存。
        prewrite_state = ""
        if is_pre_submit_write and is_guard_state:
            prewrite_state = "unknown"
            try:
                check_fields = [pf["status"], pf["fail"], pf["workid"]]
                for record in dws_client.read_records([row["recordId"]], check_fields):
                    if record.get("recordId") == row["recordId"]:
                        actual_status = _cell(record, pf["status"])
                        actual_fail = _cell(record, pf["fail"])
                        actual_wid = _cell(record, pf["workid"])
                        has_any_guard = bool(
                            actual_wid
                            or actual_status == "发布中"
                            or actual_fail.startswith(_SUBMIT_MARK)
                            or actual_fail.startswith(_DOUYIN_SUBMIT_MARK)
                            or actual_fail.startswith(_VERIFY_HINT)
                            or actual_fail.startswith(_DOUYIN_VERIFY_HINT)
                        )
                        prewrite_state = "persisted" if has_any_guard else "confirmed_absent"
                        break
            except Exception:
                prewrite_state = "unknown"
            if prewrite_state == "confirmed_absent":
                row_cells = row.setdefault("cells", {})
                row_cells.clear()
                row_cells.update(prev_cells)
        label = pf["label"]
        if status == "发布中":
            context = f"发布前未能确认钉钉状态，本次未向{label}提交"
        elif work_id:
            context = f"{label}已核实成功，作品 ID={work_id}，请补录到钉钉，不要重发"
            try:
                with (LOG_DIR / f"{platform}_待补录.txt").open("a", encoding="utf-8") as receipt:
                    receipt.write(f"{_now_str()}  钉钉记录={row['recordId']}  作品ID={work_id}\n")
            except OSError:
                pass
        else:
            context = note or status
        raise PlatformWriteError(
            f"{context}｜钉钉写回未确认：{exc}",
            status,
            work_id,
            platform,
            record_id=row.get("recordId", ""),
            cells=cells,
            submit_attempted=submit_attempted,
            prewrite_state=prewrite_state,
            expected_mark=expected_mark,
        ) from exc
    else:
        if not is_guard_state:
            row.setdefault("cells", {}).update(cells)


def execute_platform(row: dict, platform: str, *, mode: str, commit: bool,
                     confirm_public: bool, ignore_status: bool = False) -> dict:
    """执行一个平台。

    mode="dry-run" 只填表不提交；mode="publish" 才真发（还要 confirm_public）。
    commit=True 表示把结果写回主表（用户可以关掉，只看界面结果）。
    ignore_status=True 时不看主表里的「待发布」状态 —— 由 GUI 的勾选来授权。
    """
    with _publishing_scope():
        return _execute_platform_impl(
            row, platform, mode=mode, commit=commit,
            confirm_public=confirm_public, ignore_status=ignore_status,
        )


def _execute_platform_impl(row: dict, platform: str, *, mode: str, commit: bool,
                           confirm_public: bool, ignore_status: bool = False) -> dict:
    rid = row["recordId"]
    pf = PLATFORMS[platform]

    # 兜底闸：封禁的平台连执行器都不进（plan_for 已经拦了一层，这里再挡一道）
    if platform in DISABLED_PLATFORMS:
        reason = DISABLED_REASON.get(platform, f"{pf['label']} 已封禁，程序不发布")
        print(f"[{rid}][{pf['label']}] 跳过：{reason}")
        return {"recordId": rid, "平台": pf["label"], "action": "skip", "reason": reason}

    plan = plan_for(row, platform, ignore_status=ignore_status)
    if plan["action"] != "run":
        print(f"[{rid}][{pf['label']}] 跳过：{plan['reason']}")
        # 商品对应表校验不通过 = 硬拦（绝不发）。
        if plan.get("blocker") and commit:
            write_platform(row, platform, "需人工处理", note=plan["reason"][:900])
        return plan
    if plan.get("note"):
        print(f"[{rid}][{pf['label']}] 注意：{plan['note']}")
    if plan.get("商品来源"):
        print(f"[{rid}][{pf['label']}] {plan['商品来源']}")

    dry_run = mode == "dry-run"
    manual = pf.get("manual_publish", False)
    if mode == "publish" and not confirm_public:
        print(f"[{rid}][{pf['label']}] 拒绝真实发布：缺少发布确认")
        return {**plan, "reason": "未授权真实发布"}
    if dry_run and not pf["supports_dry_run"]:
        print(f"[{rid}][{pf['label']}] 演练模式跳过：该平台没有 --dry-run，"
              f"跑一次就是真发。状态保持「待发布」，等 publish 模式再执行")
        return {**plan, "skipped_platform": "no_dry_run"}
    if manual:
        print(f"[{rid}][{pf['label']}] 手动发布模式：脚本只填表并弹窗，"
              f"最后的「发布」必须由真人在浏览器里点（平台禁止工具代点发布）")

    # 淘宝光合前置硬规格体检：本地文件存在且明确违规时直接拦截，不再启动浏览器空跑。
    if platform == "tmall":
        raw_video = str(plan.get("视频") or "").strip()
        video_path = Path(raw_video) if raw_video else None
        try:
            is_reg = bool(raw_video) and video_path is not None and video_path.is_file()
        except OSError:
            is_reg = False
        if is_reg and video_path is not None:
            issues = media_probe.check_tmall_video(video_path)
            if issues:
                reason = f"{'；'.join(issues)}，未启动上传"
                if commit:
                    write_platform(row, platform, "失败", note=reason)
                runlog.record("发布执行", f"[{rid}][{pf['label']}] 发布前拦截：{reason}", level="WARN")
                print(f"[{rid}][{pf['label']}] 发布前拦截：{reason}")
                return {**plan, "ok": False, "error": reason,
                        "display_status": "失败", "pause_account": False,
                        "pause_kind": "", "pause_reason": "",
                        "precheck_blocked": True}

    started = datetime.now(TZ8)
    run_uid = uuid.uuid4().hex[:8]
    marker = f"{_SUBMIT_MARK}{started:%Y-%m-%d %H:%M} [{verification_identity(row)}] #{run_uid}"
    douyin_marker = f"{_DOUYIN_SUBMIT_MARK}{started:%Y-%m-%d %H:%M} [{verification_identity(row)}] #{run_uid}"
    if commit:
        if platform == "tmall" and not dry_run:
            note = marker
        elif platform == "douyin" and not dry_run:
            note = douyin_marker
        else:
            note = f"执行中 {_now_str()}"
        write_platform(row, platform, "发布中", note=note)

    if platform == "douyin":
        # 抖音走抖店后台「挂车短视频」，不走 mpau 创作者中心（那边没有商品入口）
        try:
            return _execute_douyin_doudian(row, plan, dry_run=dry_run, commit=commit, marker=douyin_marker)
        except PlatformWriteError:
            raise
        except PlatformError as exc:
            if commit:
                write_platform(
                    row, platform, "失败",
                    note=f"发布前校验：{exc}",
                    submit_attempted=False,
                    expected_mark=douyin_marker if not dry_run else "",
                )
            print(f"[{rid}][{pf['label']}] 发布前校验失败：{exc}")
            return {**plan, "error": str(exc), "submit_attempted": False}
        except Exception as exc:  # noqa: BLE001
            if _has_pending_marker(row, "douyin") and not dry_run:
                err_note = douyin_pending_note(douyin_marker, f"执行异常（{type(exc).__name__}: {exc}）"[:320])
                _sync_row_cells(row, platform, "需人工处理", note=err_note)
                if commit:
                    write_platform(row, platform, "需人工处理", note=err_note, submit_attempted=True)
                print(f"[{rid}][{pf['label']}] 执行异常（保留抖音防重标记转待核对）：{exc}")
                traceback.print_exc()
                return {**plan, "ok": False, "error": err_note, "display_status": "待核对", "submit_attempted": True}
            if commit:
                write_platform(row, platform, "失败", note=f"{type(exc).__name__}: {exc}"[:500], submit_attempted=False)
            print(f"[{rid}][{pf['label']}] 执行异常：{exc}")
            traceback.print_exc()
            return {**plan, "error": f"{type(exc).__name__}: {exc}"}

    commit_started = False
    try:
        decl_flag = ai_flag(row, platform)
        decl_text = declaration_for(platform, decl_flag)
        args = build_platform_args(
            platform,
            account=account_for(row, platform),
            video=plan["视频"],
            title=plan["标题"],
            desc=dws.row_value(row, "正文"),
            tags=dws.row_value(row, "话题"),
            schedule=dws.row_value(row, "定时发布"),
            dry_run=dry_run,
            goods_id=plan.get("商品ID", ""),   # 光合商品ID：只认商品对应表
            activity_topic=dws.row_value(row, "活动关键词"),
            douyin_product_link=dws.row_value(row, "抖音商品链接"),
            douyin_product_title=dws.row_value(row, "抖音商品短标题"),
            declaration=decl_text,
        )
        print(f"[{rid}][{pf['label']}] AI标注={decl_flag} → 声明：{plan['声明']}")
        print(f"[{rid}][{pf['label']}] 执行：{' '.join(args[-8:])}")
        if platform == "tmall" and not dry_run:
            # 真实发布即将进入上传器阶段：先同步内存防重标记，再置位 commit_started
            _sync_row_cells(row, platform, "发布中", note=marker)
            commit_started = True
        # 手动发布模式要等真人点，最长 70 分钟，timeout 必须比 mpau 内部等待长
        result = run_publish(args, log_dir=LOG_DIR, platform=platform,
                             timeout=4500 if manual else 1800)
    except PlatformWriteError:
        raise
    except PlatformError as exc:
        if commit_started:
            err_note = pending_note(marker, f"上传器异常中断（{type(exc).__name__}: {exc}）"[:360])
            _sync_row_cells(row, platform, "需人工处理", note=err_note)
            if commit:
                write_platform(row, platform, "需人工处理", note=err_note)
            print(f"[{rid}][{pf['label']}] 提交阶段校验异常（保留防重标记转待核对）：{exc}")
            return {**plan, "ok": False, "error": err_note, "display_status": "待核对"}
        if commit:
            write_platform(row, platform, "失败", note=f"发布前校验：{exc}")
        print(f"[{rid}][{pf['label']}] 发布前校验失败：{exc}")
        return {**plan, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        if commit_started:
            err_note = pending_note(marker, f"上传器执行或收尾异常（{type(exc).__name__}: {exc}）"[:360])
            _sync_row_cells(row, platform, "需人工处理", note=err_note)
            if commit:
                write_platform(row, platform, "需人工处理", note=err_note)
            print(f"[{rid}][{pf['label']}] 提交阶段异常（保留防重标记转待核对）：{exc}")
            traceback.print_exc()
            return {**plan, "ok": False, "error": err_note, "display_status": "待核对"}
        if commit:
            write_platform(row, platform, "失败", note=f"{type(exc).__name__}: {exc}"[:500])
        print(f"[{rid}][{pf['label']}] 执行异常：{exc}")
        traceback.print_exc()
        return {**plan, "error": f"{type(exc).__name__}: {exc}"}

    try:
        if not result["ok"]:
            reason = (f"失败，现场截图 {result['screenshot']}" if result.get("screenshot")
                      else f"mpau 退出码 {result['exit']}，日志 {result['log']}")
            note = ("[dry-run] " if dry_run else "") + reason
            pending = pause = False
            pause_kind = ""
            pause_reason = ""
            if platform == "tmall":
                note, pause, pause_kind, pause_reason = _tmall_failure_detail(result, account_for(row, platform))
                is_exit5 = bool(result.get("exit") == 5 or result.get("blocked_exit5"))
                raw_sub = result.get("submit_attempted")
                if dry_run or is_exit5:
                    pending = False
                elif raw_sub is True or result.get("submit_uncertain"):
                    pending = True
                elif raw_sub is False:
                    pending = False
                else:
                    # 兼容未显式透传 submit_attempted 的旧/外置结果：
                    # 仅当日志含明确提交前失败证据才允许判定未提交；空/截断日志保守转待核对！
                    try:
                        log_txt = Path(result["log"]).read_text(encoding="utf-8", errors="replace")
                    except (OSError, TypeError, KeyError):
                        log_txt = ""
                    pending = not has_pre_submit_failure_evidence(log_txt)
                if pending:
                    note = pending_note(marker, "上传器已尝试提交或日志截断状态未知；" + note)
            if commit:
                write_platform(
                    row, platform,
                    "需人工处理" if pending else "失败",
                    note=note,
                    submit_attempted=bool(pending),
                    expected_mark=(marker if (not pending and platform == "tmall" and not dry_run) else ""),
                )
            print(f"[{rid}][{pf['label']}] 命令失败：{note}")
            return {**plan, "result": result, "ok": False, "error": note, "log": result.get("log"),
                    "display_status": "待核对" if pending else "失败", "pause_account": pause,
                    "pause_kind": pause_kind, "pause_reason": pause_reason,
                    "submit_attempted": bool(pending)}

        if dry_run and not manual:
            if commit:
                write_platform(row, platform, "需人工处理",
                               note="dry-run 成功：已上传并填表，未提交。要真发请重新执行")
            print(f"[{rid}][{pf['label']}] dry-run 成功（未提交）")
            return {**plan, "result": result, "ok": True, "dry_run": True, "log": result.get("log")}

        # mpau 的"成功"只是走到了某个页面，必须去各自后台反查
        if platform == "tmall":
            try:
                hit = lookup_by_title(plan["标题"], account=account_for(row, platform), since=started,
                                      scheduled=dws._cmp_key(dws.row_value(row, "定时发布")),
                                      shot=LOG_DIR / f"verify_{platform}_{rid}.png")
            except Exception as exc:
                hit = {"found": False, "reason": f"作品管理页核对异常：{str(exc).splitlines()[0] if str(exc) else type(exc).__name__}"}
            if hit.get("found"):
                w = hit["hit"]
                when = getattr(w, "published_at", "") or ""
                wid = w.work_id
                note = confirmed_tmall(row, w, commit)
                audit_rejected = bool(note)
                print(f"[{rid}][光合] 反查命中：作品id={wid} 时间={when}"
                      + (f"（审核未通过：{note}）" if audit_rejected else ""))
                return {**plan, "result": result, "verify": hit,
                        "ok": not audit_rejected, "work_id": wid,
                        "audit_rejected": audit_rejected,
                        "display_status": "审核未通过" if audit_rejected else "成功",
                        "error": f"作品id={wid}；{note}" if audit_rejected else ""}

            note = pending_note(marker, hit.get("reason"))
            if commit:
                write_platform(row, platform, "需人工处理", note=note)
            print(f"[{rid}][光合] 反查不命中：{hit.get('reason')}")
            hit_pause = bool(hit.get("pause_account", False))
            hit_reason = str(hit.get("reason") or "")
            hit_kind = _classify_pause_kind(hit_reason) if hit_pause else ""
            if hit_pause and not hit_kind:
                hit_kind = "network"
            return {**plan, "result": result, "verify": hit, "ok": False, "error": note,
                    "log": result.get("log"), "display_status": "待核对",
                    "pause_account": hit_pause,
                    "pause_kind": hit_kind,
                    "pause_reason": _short_pause_reason(hit_reason) if hit_pause else ""}

        hit = platform_lookup(platform, plan["标题"], account_for(row, platform))
        if hit.get("found"):
            if commit:
                write_platform(row, platform, "成功", work_id=hit.get("work_id", ""), note="")
            print(f"[{rid}][{pf['label']}] 反查命中：作品id={hit.get('work_id')} 时间={hit.get('when')}")
            return {**plan, "result": result, "verify": hit, "ok": True,
                    "work_id": hit.get("work_id", "")}

        note = f"已提交发布但后台反查不命中：{hit.get('reason')}"
        if commit:
            write_platform(row, platform, "需人工处理", note=note)
        print(f"[{rid}][{pf['label']}] 反查不命中：{hit.get('reason')}（状态置「需人工处理」）")
        return {**plan, "result": result, "verify": hit, "ok": False, "error": note,
                "log": result.get("log")}
    except PlatformWriteError:
        raise
    except Exception as exc:  # noqa: BLE001
        if commit_started:
            err_note = pending_note(marker, f"提交后结果处理异常（{type(exc).__name__}: {exc}）"[:360])
            _sync_row_cells(row, platform, "需人工处理", note=err_note)
            if commit:
                write_platform(row, platform, "需人工处理", note=err_note)
            print(f"[{rid}][{pf['label']}] 提交后结果处理异常（保留防重标记转待核对）：{exc}")
            traceback.print_exc()
            return {**plan, "ok": False, "error": err_note, "display_status": "待核对"}
        raise


def execute_row(row: dict, *, mode: str, commit: bool, confirm_public: bool,
                platforms: list[str] | None = None, ignore_status: bool = True,
                cancel_event: threading.Event | None = None) -> dict:
    """按平台顺序执行该行里选中的平台，彼此互不阻断；支持按平台边界响应 cancel_event。"""
    rid = row["recordId"]
    outs = {}
    with _publishing_scope():
        for key in PLATFORM_ORDER:
            from ..lifecycle import stopping
            if stopping() or (cancel_event is not None and cancel_event.is_set()):
                break
            if platforms is not None and key not in platforms:
                continue
            try:
                outs[key] = execute_platform(row, key, mode=mode, commit=commit,
                                             confirm_public=confirm_public,
                                             ignore_status=ignore_status)
            except PlatformWriteError as exc:
                print(f"[{rid}][{PLATFORMS[key]['label']}] {exc}")
                is_net_pause = (
                    dws_client.is_retryable_dws_error(exc.__cause__)
                    or isinstance(exc.__cause__, subprocess.TimeoutExpired)
                )
                is_pre_submit_fail = (not exc.work_id) and exc.status == "发布中"
                fail_text = str((exc.cells or {}).get(PLATFORMS[key]["fail"]) or "")
                is_verify_note = fail_text.startswith(_VERIFY_HINT) or fail_text.startswith(_DOUYIN_VERIFY_HINT)

                # PROBE-J：预写「发布中」成功 → 提交前明确失败(submit_attempted=False) → 写回「失败」又断网
                if (
                    exc.submit_attempted is False
                    and not exc.work_id
                    and not is_verify_note
                    and exc.status == "失败"
                    and bool(exc.cells)
                ):
                    exp_mark = exc.expected_mark or _cell(row, PLATFORMS[key]["fail"])
                    outs[key] = {
                        "recordId": rid,
                        "ok": False,
                        "work_id": "",
                        "error": str(exc),
                        "pause_account": is_net_pause,
                        "pause_kind": "network" if is_net_pause else "",
                        "pause_reason": _short_pause_reason(str(exc)) if is_net_pause else "",
                        "display_status": "预写待清理·网络失败",
                        "submit_attempted": False,
                        "cleanup_cells": dict(exc.cells),
                        "cleanup_expected_mark": exp_mark,
                    }
                    continue

                attach_writeback = bool(
                    exc.cells
                    and not is_pre_submit_fail
                    and (bool(exc.work_id) or is_verify_note)
                )
                if is_pre_submit_fail:
                    # 仅当服务端明确确认无保护态（confirmed_absent）才可视为未提交可安全重试；
                    # unknown/persisted 严禁清空保护态，交由核查兜底。
                    can_retry_prewrite = exc.prewrite_state == "confirmed_absent"
                    entry = {
                        "recordId": rid,
                        "ok": False,
                        "work_id": "",
                        "error": str(exc),
                        "pause_account": is_net_pause,
                        "pause_kind": "network" if is_net_pause else "",
                        "pause_reason": _short_pause_reason(str(exc)) if is_net_pause else "",
                        "display_status": "回写未确认",
                        "submit_attempted": not can_retry_prewrite,
                        "prewrite_state": exc.prewrite_state,
                    }
                else:
                    entry = {
                        "recordId": rid,
                        "ok": bool(exc.work_id),
                        "work_id": exc.work_id,
                        "error": str(exc),
                        "pause_account": is_net_pause,
                        "pause_kind": "network" if is_net_pause else "",
                        "pause_reason": _short_pause_reason(str(exc)) if is_net_pause else "",
                        "display_status": "已发布·待补录" if exc.work_id else "回写未确认",
                        "submit_attempted": True if exc.submit_attempted is None else bool(exc.submit_attempted),
                    }
                if attach_writeback and exc.cells:
                    entry["writeback_cells"] = dict(exc.cells)
                outs[key] = entry
            except Exception as exc:  # noqa: BLE001
                print(f"[{rid}][{PLATFORMS[key]['label']}] 执行异常：{exc}")
                traceback.print_exc()
                existing_wid = _cell(row, PLATFORMS[key]["workid"])
                if existing_wid:
                    outs[key] = {"ok": True, "work_id": existing_wid, "error": str(exc)}
                elif _has_pending_marker(row, key):
                    existing_marker = _extract_marker(row, key)
                    if key == "douyin":
                        guard_note = douyin_pending_note(existing_marker, f"执行器异常（{type(exc).__name__}: {exc}）"[:320])
                    else:
                        guard_note = pending_note(existing_marker, f"执行器异常（{type(exc).__name__}: {exc}）"[:360])
                    _sync_row_cells(row, key, "需人工处理", note=guard_note)
                    try:
                        if commit:
                            write_platform(row, key, "需人工处理", note=guard_note, submit_attempted=True)
                    except Exception as exc2:  # noqa: BLE001
                        print(f"  写待核对状态也没成功：{exc2}")
                    outs[key] = {"ok": False, "error": guard_note, "display_status": "待核对", "submit_attempted": True}
                else:
                    try:
                        if commit:
                            write_platform(row, key, "失败", note=f"执行器异常 {type(exc).__name__}: {exc}", submit_attempted=False)
                    except Exception as exc2:  # noqa: BLE001
                        print(f"  写失败状态也没成功：{exc2}")
                    outs[key] = {"error": str(exc)}
    if not outs:
        print(f"[{rid}] 没勾选任何平台，跳过")
    return outs


def classify_publish_outcome(key: str, res: dict, row: dict | None = None) -> str:
    """将单平台执行结果归类为严格互斥状态之一，供自动监控引擎统一决策。

    返回值：
    - "done"                      : 已成功且写回钉钉，或合法跳过无需处理
    - "audit_rejected"            : 平台审核驳回/未通过（已有 work_id 永不重发，且绝不标成功）
    - "retry_writeback"           : 视频已发布成功（work_id 非空）但写回钉钉失败 → 仅补写钉钉，绝不重发
    - "retry_cleanup_and_publish" : 预写「发布中」后提交前失败且写回「失败」又断网 → 先清理服务端「发布中」再重发
    - "readonly_recheck"          : 光合已点提交或预写未知/已落库待核对 → 仅允许只读反查核销，绝不重发
    - "retry_publish"             : 明确提交前网络失败（无 work_id、未点提交、非待核对）→ 可安全重发
    - "pause_login"               : 登录态失效 → 立即暂停该账号监控并提示扫码
    - "terminal_fail"             : 其他业务失败/参数错/退出码 5/抖音已提交异常 → 移出队列不死循环
    """
    res = res or {}
    platform = str(key or "").strip().lower()
    display = str(res.get("display_status") or "").strip()
    work_id = str(res.get("work_id") or "").strip()
    pause_kind = str(res.get("pause_kind") or "").strip().lower()
    writeback_cells = res.get("writeback_cells")
    cleanup_cells = res.get("cleanup_cells")
    error_text = str(res.get("error") or "")
    raw_result = res.get("result") if isinstance(res.get("result"), dict) else {}
    submit_attempted = bool(res.get("submit_attempted") or raw_result.get("submit_attempted"))
    row_has_pending = bool(row and _has_pending_marker(row, platform)) if platform in PLATFORMS else False
    row_has_workid = bool(row and platform in PLATFORMS and _cell(row, PLATFORMS[platform]["workid"]))

    # 1. 视频已发布成功（work_id 非空）但钉钉写回失败 → 仅补写钉钉，绝不重发
    if (work_id or row_has_workid) and (display == "已发布·待补录" or bool(writeback_cells)):
        return "retry_writeback"

    # 2. 平台审核未通过/驳回（终态，已有 work_id 永不重发，且 UI 绝不标绿成「成功」）
    if res.get("audit_rejected") or display == "审核未通过":
        return "audit_rejected"

    # 3. PROBE-J：明确 submit_attempted=False 的提交前失败写「失败」断网，携带 cleanup_cells 待清理预写
    if (
        bool(cleanup_cells)
        and res.get("submit_attempted") is False
        and not work_id
        and not row_has_workid
        and _VERIFY_HINT not in error_text
        and _DOUYIN_VERIFY_HINT not in error_text
        and "退出码 5" not in error_text
        and "安全软件" not in error_text
    ):
        if pause_kind == "login":
            return "pause_login"
        if pause_kind == "network":
            return "retry_cleanup_and_publish"
        return "terminal_fail"

    # 4. 待核对 / 已提交或预写未知保护态 → 绝不重发；若登录已失效先暂停登录，光合否则只读反查
    if display == "待核对" or (row_has_pending and not work_id and not res.get("ok")):
        if pause_kind == "login":
            return "pause_login"
        if platform == "tmall":
            return "readonly_recheck"
        return "terminal_fail"

    # 5. 无 work_id 但带待核对补写数据（如光合提交后写回待核对断网）
    if writeback_cells and not work_id:
        if platform == "tmall" and (row_has_pending or _VERIFY_HINT in error_text):
            return "readonly_recheck"
        return "terminal_fail"

    # 6. 已成功且已写回，或合法跳过
    if res.get("ok"):
        return "done"
    if res.get("action") == "skip" or res.get("skipped_platform"):
        return "done"

    # 7. 登录失效 → 立即暂停该账号监控并提示扫码
    if pause_kind == "login":
        return "pause_login"

    # 8. 明确提交前网络失败 → 允许自动安全重发
    if (
        pause_kind == "network"
        and not submit_attempted
        and not work_id
        and not row_has_workid
        and not row_has_pending
        and display not in ("待核对", "已发布·待补录")
        and "退出码 5" not in error_text
        and "安全软件" not in error_text
    ):
        return "retry_publish"

    # 9. 所有其他业务失败/参数错/退出码 5/抖音已提交异常
    return "terminal_fail"
