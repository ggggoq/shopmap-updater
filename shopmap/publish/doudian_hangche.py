"""抖店「挂车短视频」发布器（dry-run 优先）。

抖店后台整体渲染在 iframe 里，page 级定位会命中壳中的隐藏副本，
所以所有定位都走 frame-aware。

dry-run 模式：只填表不点发布，不消耗「今日挂车可发 N 条」额度。

已实测的表单结构（2026-11-26，店铺「馋嘴狗童装旗舰店」）：
  小黄车设置 *  添加小黄车商品 -> [选择商品] 弹层（386 条 / 10 条每页 / 39 页）
                 小黄车标题  <=12 字
  视频素材 *    上传视频
  作品描述      0/1000，#添加话题，添加电商
  更多设置 *
    自主声明 *  弹层 6 选 1：内容由AI生成 / 内容为个人观点或见解 / 内容为转载信息
                 / 内容含营销推广信息 / 虚构演绎，仅供娱乐 / 无需添加自主声明
    看后搜配置  设置看后搜词 <=3 个
    发布时间    立即发布 / 定时发布（支持未来 2 小时-14 天）
"""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import sys
from pathlib import Path

from patchright.async_api import async_playwright

from ..settings import chromium_path, douyin_shop_cookie, log_dir, work_dir

STATE = douyin_shop_cookie()
LOG = log_dir() / "doudian_hangche.log"
SHOT_DIR = work_dir() / "mpau-evidence"
SHORT_VIDEO_URL = "https://fxg.jinritemai.com/ffa/content-tool/short-video"

XHC_TITLE_MAX = 12      # 小黄车标题 0/12
DESC_MAX = 1000         # 作品描述 0/1000
SEARCH_WORDS_MAX = 3    # 看后搜词 0/3
TIMING_NOTE = "支持未来2小时-14天内的定时发布"

STATEMENTS = {
    "ai": "内容由AI生成",
    "personal": "内容为个人观点或见解",
    "repost": "内容为转载信息",
    "marketing": "内容含营销推广信息",
    "fiction": "虚构演绎，仅供娱乐",
    "none": "无需添加自主声明",
}

_OUT: list[str] = []

_LOGIN_URL_RE = re.compile(
    r"(?:^|[/?#&.=_-])(?:login|passport)(?:[/?#&.=_-]|$)|/login\b|/passport\b",
    re.I,
)
_LOGIN_TEXT_RE = re.compile(
    r"未登录|登录失效|登录已过期|登录状态已失效|扫码登录|账号密码登录|请先登录|cookie.*(?:missing|expired|失效)",
    re.I,
)
_NET_ERR_RE = re.compile(
    r"Timeout|net::ERR_|ERR_CONNECTION|ERR_TIMED_OUT|ERR_NAME_NOT_RESOLVED|"
    r"ERR_NETWORK_CHANGED|ERR_PROXY|ERR_INTERNET_DISCONNECTED|"
    r"TargetClosedError|Target page, context or browser has been closed|"
    r"Connection closed|ECONNRESET|ETIMEDOUT|网络异常|连接超时|无法连接",
    re.I,
)


def _classify_error_kind(
    *,
    rc: int,
    submit_attempted: bool,
    url: str = "",
    text: str = "",
    explicit_kind: str = "",
) -> str:
    if rc == 0:
        return ""
    if submit_attempted:
        # 一旦已进入点击「发布」阶段，严禁归类为可自动重发的 network 错误
        if explicit_kind == "submit_unknown":
            return "submit_unknown"
        if explicit_kind == "login" or _LOGIN_URL_RE.search(url) or _LOGIN_TEXT_RE.search(text):
            return "login"
        return "submit_unknown"
    if explicit_kind in ("login", "network", "business"):
        return explicit_kind
    if _LOGIN_URL_RE.search(url) or _LOGIN_TEXT_RE.search(text):
        return "login"
    if _NET_ERR_RE.search(text):
        return "network"
    return "business"


async def _dispose_handle(handle) -> None:
    disp = getattr(handle, "dispose", None)
    if callable(disp):
        try:
            res = disp()
            if inspect.isawaitable(res):
                await res
        except Exception:
            pass


async def _scan_publish_candidates(page, owned_handles: list) -> list[tuple[object, object]]:
    """全页全 frame 全量扫描：先通过 element_handle() 固定 DOM 节点（无能力或返 None 即抛错），
    再在固定句柄本身核验可见、可用与精确文本「发布」；不符条件的句柄立即 dispose。"""
    candidates: list[tuple[object, object]] = []
    frames = list(getattr(page, "frames", ()) or ())
    for fr in frames:
        loc = fr.get_by_text("发布", exact=True)
        n = int(await loc.count())
        for i in range(n):
            el = loc.nth(i)
            eh_fn = getattr(el, "element_handle", None)
            if not callable(eh_fn):
                raise RuntimeError("Locator 缺少 element_handle 能力，无法固定目标 DOM 节点")
            handle = await eh_fn()
            if handle is None:
                raise RuntimeError("element_handle 返回 None，目标节点已分离")
            keep = False
            try:
                if not await handle.is_visible():
                    continue
                is_enabled_fn = getattr(handle, "is_enabled", None)
                if callable(is_enabled_fn) and not await is_enabled_fn():
                    continue
                inner_text_fn = getattr(handle, "inner_text", None)
                if callable(inner_text_fn):
                    txt = str(await inner_text_fn() or "").strip()
                    if txt != "发布":
                        continue
                keep = True
            finally:
                if not keep:
                    await _dispose_handle(handle)
            owned_handles.append(handle)
            candidates.append((fr, handle))
            if len(candidates) >= 2:
                return candidates
    return candidates


async def _click_final_publish_once(page, log, state: dict) -> tuple[str, str]:
    """最终「发布」按钮严格一次性点击：
    1) 初次全页全 frame 全量扫描（不截断前 10、不吞异常），通过 element_handle() 固定原候选 DOM 节点；
    2) 累计发现第 2 个可见可用候选立即阻断返 AMBIGUOUS（submit_attempted=False, 0 次点击）；
    3) len==1 时对固定原节点滚动，随后执行第二次全页全 frame 全量扫描，确认仍唯一且为同一 DOM 节点
       （frame.evaluate("([a, b]) => a === b") 或同对象身份）且可见/可用/精确文本仍为「发布」；
    4) 全部通过后才置位 state["submit_attempted"] = True，并对固定原节点调用唯一 1 次 click(timeout=15000)；
       点击抛异常立即返 ("UNKNOWN", detail)，严禁 continue/二次点击/JS 兜底。
    """
    owned_handles: list = []
    try:
        try:
            candidates = await _scan_publish_candidates(page, owned_handles)
        except Exception as exc:
            err_text = f"{type(exc).__name__}: {str(exc)[:220]}"
            msg = f"扫描「发布」按钮时发生异常，已零点击中止：{err_text}"
            state["submit_attempted"] = False
            state["error_kind"] = "business"
            state["detail"] = msg
            log(f"❌ 16. 点「发布」-> SCAN_ERROR（{msg}）")
            return "SCAN_ERROR", msg

        if len(candidates) >= 2:
            msg = "页面发现多个（>=2）可见可用的「发布」按钮，存在歧义已阻断提交"
            state["submit_attempted"] = False
            state["error_kind"] = "business"
            state["detail"] = msg
            log(f"❌ 16. 点「发布」-> AMBIGUOUS（{msg}）")
            return "AMBIGUOUS", msg

        if len(candidates) == 0:
            msg = "未找到可见可点击的「发布」按钮，未提交"
            state["submit_attempted"] = False
            state["error_kind"] = "business"
            state["detail"] = msg
            log(f"❌ 16. 点「发布」-> NOT_FOUND（{msg}）")
            return "NOT_FOUND", msg

        orig_frame, orig_handle = candidates[0]
        try:
            scroll_fn = getattr(orig_handle, "scroll_into_view_if_needed", None)
            if callable(scroll_fn):
                try:
                    sig = inspect.signature(scroll_fn)
                    accepts_timeout = "timeout" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    )
                except (TypeError, ValueError):
                    accepts_timeout = True
                if accepts_timeout:
                    await scroll_fn(timeout=5000)
                else:
                    await scroll_fn()
            # 滚动后二次全页全 frame 全量扫描：验证唯一性未变化且仍为同一 DOM 节点
            rescan = await _scan_publish_candidates(page, owned_handles)
        except Exception as exc:
            err_text = f"{type(exc).__name__}: {str(exc)[:220]}"
            msg = f"滚动或二次扫描「发布」按钮异常，已零点击中止：{err_text}"
            state["submit_attempted"] = False
            state["error_kind"] = "business"
            state["detail"] = msg
            log(f"❌ 16. 点「发布」-> SCAN_ERROR（{msg}）")
            return "SCAN_ERROR", msg

        if len(rescan) >= 2:
            msg = "滚动后页面出现多个（>=2）可见可用的「发布」按钮，存在歧义已零点击中止"
            state["submit_attempted"] = False
            state["error_kind"] = "business"
            state["detail"] = msg
            log(f"❌ 16. 点「发布」-> AMBIGUOUS（{msg}）")
            return "AMBIGUOUS", msg

        if len(rescan) == 0:
            msg = "滚动后二次全量扫描未找到可见可用的「发布」按钮，已零点击中止"
            state["submit_attempted"] = False
            state["error_kind"] = "business"
            state["detail"] = msg
            log(f"❌ 16. 点「发布」-> DRIFTED（{msg}）")
            return "DRIFTED", msg

        curr_frame, curr_handle = rescan[0]
        try:
            same_node = False
            if curr_frame is orig_frame:
                if orig_handle is curr_handle:
                    same_node = True
                else:
                    eval_fn = getattr(orig_frame, "evaluate", None)
                    if callable(eval_fn):
                        same_node = bool(await eval_fn("([a, b]) => a === b", [orig_handle, curr_handle]))
            if not same_node:
                msg = "滚动后「发布」按钮 DOM 节点已被替换或漂移，已零点击中止"
                state["submit_attempted"] = False
                state["error_kind"] = "business"
                state["detail"] = msg
                log(f"❌ 16. 点「发布」-> DRIFTED（{msg}）")
                return "DRIFTED", msg

            if not await orig_handle.is_visible():
                msg = "点击前复验「发布」按钮已不可见，已零点击中止"
                state["submit_attempted"] = False
                state["error_kind"] = "business"
                state["detail"] = msg
                log(f"❌ 16. 点「发布」-> DRIFTED（{msg}）")
                return "DRIFTED", msg
            is_enabled_fn = getattr(orig_handle, "is_enabled", None)
            if callable(is_enabled_fn) and not await is_enabled_fn():
                msg = "点击前复验「发布」按钮已不可用，已零点击中止"
                state["submit_attempted"] = False
                state["error_kind"] = "business"
                state["detail"] = msg
                log(f"❌ 16. 点「发布」-> DRIFTED（{msg}）")
                return "DRIFTED", msg
            inner_text_fn = getattr(orig_handle, "inner_text", None)
            if callable(inner_text_fn):
                btn_txt = str(await inner_text_fn() or "").strip()
                if btn_txt != "发布":
                    msg = f"点击前复验按钮文本已漂移为 {btn_txt!r}，已零点击中止"
                    state["submit_attempted"] = False
                    state["error_kind"] = "business"
                    state["detail"] = msg
                    log(f"❌ 16. 点「发布」-> DRIFTED（{msg}）")
                    return "DRIFTED", msg
        except Exception as exc:
            err_text = f"{type(exc).__name__}: {str(exc)[:220]}"
            msg = f"点击前复验「发布」按钮异常，已零点击中止：{err_text}"
            state["submit_attempted"] = False
            state["error_kind"] = "business"
            state["detail"] = msg
            log(f"❌ 16. 点「发布」-> SCAN_ERROR（{msg}）")
            return "SCAN_ERROR", msg

        # 一旦进入唯一点击动作，立即永久置位 submit_attempted=True，绝不重试/换 frame/JS 兜底
        state["submit_attempted"] = True
        try:
            await orig_handle.click(timeout=15000)
        except Exception as exc:
            err_text = f"{type(exc).__name__}: {str(exc)[:240]}"
            msg = f"已触发点击「发布」但提交结果未知（严禁二次点击）：{err_text}"
            state["submit_attempted"] = True
            state["error_kind"] = "submit_unknown"
            state["detail"] = msg
            log(f"❌ 16. 点「发布」异常（submit_unknown）：{err_text}")
            return "UNKNOWN", msg

        log("16. 点「发布」-> CLICKED")
        return "CLICKED", ""
    finally:
        seen_ids: set[int] = set()
        for h in owned_handles:
            hid = id(h)
            if hid in seen_ids:
                continue
            seen_ids.add(hid)
            await _dispose_handle(h)


def emit(s: str = "") -> None:
    _OUT.append(s)
    try:
        LOG.write_text("\n".join(_OUT), encoding="utf-8")
    except Exception:
        pass


# ---------------------------------------------------------------- 定位工具

async def _frames_with(page, selector: str, min_count: int = 1):
    for fr in page.frames:
        try:
            loc = fr.locator(selector)
            if await loc.count() >= min_count:
                return fr, loc
        except Exception:
            continue
    return None, None


async def click_text(page, text: str, exact: bool = False, timeout_ms: int = 12000) -> str:
    for fr in page.frames:
        try:
            loc = fr.get_by_text(text, exact=exact)
            n = await loc.count()
            for i in range(min(n, 6)):
                el = loc.nth(i)
                if not await el.is_visible():
                    continue
                await el.scroll_into_view_if_needed(timeout=5000)
                await el.click(timeout=timeout_ms)
                return "frame"
        except Exception:
            continue
    for fr in page.frames:
        try:
            hit = await fr.evaluate(
                """(t) => {
                    const els=[...document.querySelectorAll('button,div,span,a')];
                    const c=els.filter(e=>{const x=(e.innerText||'').trim();return x&&x.includes(t)&&x.length<t.length+14;});
                    c.sort((a,b)=>(a.innerText||'').length-(b.innerText||'').length);
                    if(c[0]){c[0].click();return true;}
                    return false;
                }""",
                text,
            )
            if hit:
                return "js"
        except Exception:
            continue
    return "FAILED"


async def pick_radio_by_text(page, text: str) -> str:
    """按文案挑 radio（自主声明 6 选 1、立即/定时发布、挂车/非挂车）。

    antd 的 radio input 本身不可见，真正可点的是包着它的 label。
    """
    fr, loc = await _frames_with(page, "input[type=radio]", 1)
    if fr is None:
        return "NO_RADIO"
    idx = await fr.evaluate(
        """(t) => {
            const rs=[...document.querySelectorAll('input[type=radio]')];
            // 先找「祖先文本与目标完全相等」的 radio：
            // 只用 includes 会被整个弹层的文本误命中，导致总是选中第一个选项。
            for(let i=0;i<rs.length;i++){
                let p=rs[i].parentElement;
                for(let k=0;k<6&&p;k++,p=p.parentElement){
                    if((p.innerText||'').trim()===t) return i;
                }
            }
            // 退路：祖先文本包含目标且足够短
            for(let i=0;i<rs.length;i++){
                let p=rs[i].parentElement;
                for(let k=0;k<6&&p;k++,p=p.parentElement){
                    const tx=(p.innerText||'').trim();
                    if(tx && tx.includes(t) && tx.length<=t.length+8) return i;
                }
            }
            return -1;
        }""",
        text,
    )
    if idx is None or idx < 0:
        return "NOT_FOUND"
    radios = fr.locator("input[type=radio]")
    el = radios.nth(idx)
    try:
        await el.scroll_into_view_if_needed(timeout=5000)
    except Exception:
        pass
    try:
        await el.click(timeout=8000, force=True)
        return "ok"
    except Exception:
        try:
            await el.locator("xpath=..").click(timeout=8000, force=True)
            return "ok(label)"
        except Exception as e:
            return f"CLICK_FAIL:{type(e).__name__}"


async def fill_search_words(page, words: list[str]) -> str:
    """看后搜词：tag 型输入框，输入后回车成一个词，最多 3 个。"""
    fr, loc = None, None
    for sel in ("input[class*='tag-inpu']", "input[placeholder='请输入']"):
        fr, loc = await _frames_with(page, sel, 1)
        if fr is not None:
            break
    if fr is None:
        return "NO_INPUT"
    el = loc.first
    try:
        await el.scroll_into_view_if_needed(timeout=5000)
        await el.click(timeout=8000, force=True)
    except Exception:
        pass
    done = 0
    for w in words:
        w = w.strip()
        if not w:
            continue
        try:
            await el.fill("")
            await el.type(w, delay=60)
            await el.press("Enter")
            await asyncio.sleep(1.2)
            done += 1
        except Exception as e:
            return f"PARTIAL:{done}/{len(words)}:{type(e).__name__}"
    return f"ok:{done}"


async def set_publish_time(page, when: str) -> str:
    """发布时间：'立即' 或 'YYYY-MM-DD HH:MM'。

    实测教训：antd 风格 picker **外部 fill 不触发 onChange**，
    填完回读输入框看着是对的，平台实际用的仍是「现在+2小时」。
    必须在面板里真点：td[title=日期] + 时间面板的时/分 cell + 确定。
    """
    if when in ("", "立即", "立即发布"):
        r = await pick_radio_by_text(page, "立即发布")
        await asyncio.sleep(2)
        return f"立即发布->{r}"

    r = await pick_radio_by_text(page, "定时发布")
    if r != "ok":
        return f"定时发布 radio 失败:{r}"
    await asyncio.sleep(3)

    fr, loc = await _frames_with(page, "input[placeholder='请选择日期']", 1)
    if fr is None:
        return "NO_DATE_INPUT"
    el = loc.first
    try:
        await el.scroll_into_view_if_needed(timeout=5000)
        await el.click(timeout=10000)
    except Exception:
        await el.click(timeout=10000, force=True)
    await asyncio.sleep(4)

    parts = when.split()
    date_part = parts[0]
    hh, mm = parts[1].split(":")

    # 1) 选日期
    date_cells = fr.locator(f"td[title='{date_part}']")
    if await date_cells.count() == 0:
        return f"DATE_CELL_NOT_FOUND:{date_part}"
    await date_cells.first.scroll_into_view_if_needed(timeout=5000)
    await date_cells.first.click(timeout=10000)
    await asyncio.sleep(3)

    # 2) 选时分（时间面板三列：时/分/秒，按 x 坐标分列）
    async def time_cells():
        items = await fr.evaluate(
            """() => {
                const cells=[...document.querySelectorAll('.aurora-picker-time-panel-cell')];
                return cells.map((e,i)=>{
                    const r=e.getBoundingClientRect();
                    return {i, t:(e.innerText||'').trim(), x:Math.round(r.x)};
                });
            }"""
        )
        loc2 = fr.locator(".aurora-picker-time-panel-cell")
        return items, loc2

    items, tcells = await time_cells()
    if not items:
        return "NO_TIME_CELLS"
    xs = sorted({it["x"] for it in items})
    hcol = xs[0]
    mcol = xs[1] if len(xs) > 1 else xs[0]
    hhits = [it for it in items if abs(it["x"] - hcol) <= 4 and it["t"] == hh]
    if not hhits:
        return f"HOUR_NOT_FOUND:{hh} (cols={xs})"
    await tcells.nth(hhits[0]["i"]).scroll_into_view_if_needed(timeout=5000)
    await tcells.nth(hhits[0]["i"]).click(timeout=8000)
    await asyncio.sleep(2)

    items, tcells = await time_cells()      # 面板可能重绘，重新取
    mhits = [it for it in items if abs(it["x"] - mcol) <= 4 and it["t"] == mm]
    if mhits:
        await tcells.nth(mhits[0]["i"]).scroll_into_view_if_needed(timeout=5000)
        await tcells.nth(mhits[0]["i"]).click(timeout=8000)
        await asyncio.sleep(2)
    else:
        return f"MINUTE_NOT_FOUND:{mm}"

    # 3) 确定（picker 底部的确定按钮）
    ok_btn = fr.locator("[class*='picker'] button:has-text('确定')")
    if await ok_btn.count():
        await ok_btn.first.click(timeout=8000)
        ok = "frame"
    else:
        ok = await click_text(page, "确定", exact=True)
    await asyncio.sleep(3)

    val = await el.input_value()
    good = val.startswith(when[:16])
    return f"{'ok' if good else 'MISMATCH'}:{val} (确定={ok})"


async def scroll_to_text(page, text: str) -> bool:
    """把某个区块标题滚到视口顶部（按文本锚定，不猜滚动容器）。"""
    for fr in page.frames:
        try:
            hit = await fr.evaluate(
                """(t) => {
                    const els=[...document.querySelectorAll('div,span,label,h1,h2,h3,h4,p')];
                    const e=els.find(x=>{
                        const tx=(x.innerText||'').trim();
                        return tx===t || (tx.includes(t) && tx.length < t.length+6);
                    });
                    if(!e) return false;
                    e.scrollIntoView({block:'start'});
                    return true;
                }""",
                text,
            )
            if hit:
                return True
        except Exception:
            continue
    return False


async def wait_upload_done(page, timeout: int = 420) -> str:
    """等视频上传+封面帧生成完。

    实测：set_input_files 后抖店仍显示「上传中 99.94%」，
    封面帧（带 00:xx 时长的缩略图）出现才代表素材区可编辑。
    """
    deadline = timeout
    waited = 0
    last = ""
    while waited < deadline:
        try:
            body = await page.locator("body").inner_text(timeout=10000)
        except Exception:
            body = ""
        uploading = "上传中" in body
        has_cover = "设置封面" in body
        if not uploading and has_cover:
            return f"ok after {waited}s"
        last = "上传中" if uploading else ("等封面" if not has_cover else "?")
        await asyncio.sleep(5)
        waited += 5
    return f"TIMEOUT after {waited}s (last={last})"


async def wait_for_text(page, text: str, timeout: int = 30) -> bool:
    """等某段文案出现（弹层是异步渲染的，固定 sleep 会随机失败）。"""
    waited = 0
    while waited < timeout:
        for fr in page.frames:
            try:
                body = await fr.locator("body").inner_text(timeout=5000)
            except Exception:
                continue
            if text in body:
                return True
        await asyncio.sleep(2)
        waited += 2
    return False


async def wait_for_selector(page, selector: str, min_count: int = 1, timeout: int = 30):
    """等某个选择器出现，返回 (frame, locator)。"""
    waited = 0
    while waited < timeout:
        fr, loc = await _frames_with(page, selector, min_count)
        if fr is not None:
            return fr, loc
        await asyncio.sleep(2)
        waited += 2
    return None, None


# 「选择商品」弹层里的商品编号输入框。
# 抖店 2026-12-01 把类名前缀 auxo- 改成 aurora-，拼哈希的类名（auxo-input-borderless、
# auxiliary...）全部失效，所以这里不认类名，走结构：
#   ① 找文本为「查询」的按钮；② 逐级往上找 querySelectorAll('input[placeholder="请输入"]')
#   最多的祖先 = 弹层容器；③ 取其中第 2 个可见输入框（第1个=商品名称，第2个=商品编号）；
#   ④ 打 data-qw-gid="1" 标记，交给 Playwright 填值。
_MARK_GID_JS = """() => {
  const btns = [...document.querySelectorAll('button,span,div,a')]
      .filter(e => (e.innerText || '').trim() === '查询');
  if (!btns.length) return false;
  let best = null, bestN = 1, node = btns[0];
  for (let i = 0; i < 8 && node; i++) {
    node = node.parentElement;
    if (!node) break;
    const ins = [...node.querySelectorAll('input[placeholder="请输入"]')]
        .filter(e => e.offsetWidth || e.offsetHeight);
    if (ins.length > bestN) { bestN = ins.length; best = node; }
  }
  if (!best) return false;
  const ins = [...best.querySelectorAll('input[placeholder="请输入"]')]
      .filter(e => e.offsetWidth || e.offsetHeight);
  if (ins.length < 2) return false;
  ins[0].removeAttribute('data-qw-gid');
  ins[1].setAttribute('data-qw-gid', '1');
  return true;
}"""


async def _mark_goods_filter(page, timeout: int = 40) -> bool:
    """在「选择商品」弹层里标记商品编号输入框，返回是否标记成功。"""
    waited = 0
    while waited < timeout:
        for fr in page.frames:
            try:
                if await fr.evaluate(_MARK_GID_JS):
                    return True
            except Exception:
                continue
        await asyncio.sleep(2)
        waited += 2
    return False


# ---------------------------------------------------------------- 主流程

async def run(video: str, goods_id: str = "", xhc_title: str = "", title: str = "",
              desc: str = "", publish: bool = False, publish_time: str = "立即",
              statement: str = "ai", search_words: list[str] | None = None,
              _state: dict | None = None) -> int:
    state = _state if isinstance(_state, dict) else {}
    state["submit_attempted"] = False
    state.setdefault("error_kind", "")
    state.setdefault("detail", "")
    state.setdefault("last_url", "")

    LOG.parent.mkdir(parents=True, exist_ok=True)
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    _OUT.clear()
    hangche = bool(goods_id.strip())
    emit(f"=== 抖店挂车短视频 {'【真发布】' if publish else '【dry-run，不点发布】'} ===")
    emit(f"模式: {'挂车（关联商品）' if hangche else '非挂车'}")
    emit(f"视频: {video}")
    emit(f"商品编号: {goods_id or '-'}")
    emit(f"小黄车标题: {xhc_title or '-'} ({len(xhc_title)}/{XHC_TITLE_MAX})")
    emit(f"标题: {title}")
    emit(f"描述: {(desc[:80] + '...') if len(desc) > 80 else desc}")
    emit(f"自主声明: {STATEMENTS.get(statement, statement)}")
    emit(f"看后搜词: {search_words or []}")
    emit(f"发布时间: {publish_time}")

    if hangche and len(xhc_title) > XHC_TITLE_MAX:
        msg = f"小黄车标题超长（{len(xhc_title)}>{XHC_TITLE_MAX}），中止"
        emit(f"❌ {msg}")
        state["error_kind"] = "business"
        state["detail"] = msg
        return 2
    if hangche and not xhc_title.strip():
        msg = "选了商品就必须有小黄车标题（≤12字），中止"
        emit(f"❌ {msg}")
        state["error_kind"] = "business"
        state["detail"] = msg
        return 2
    if search_words and len(search_words) > SEARCH_WORDS_MAX:
        msg = f"看后搜词 {len(search_words)} 个，超过上限 {SEARCH_WORDS_MAX}，中止"
        emit(f"❌ {msg}")
        state["error_kind"] = "business"
        state["detail"] = msg
        return 2
    if not Path(video).is_file():
        msg = f"视频文件不存在: {video}"
        emit(f"❌ {msg}")
        state["error_kind"] = "business"
        state["detail"] = msg
        return 2

    if not STATE.is_file():
        msg = f"抖店登录态不存在或已失效，请先扫码登录（{STATE}）"
        emit(f"❌ {msg}")
        state["error_kind"] = "login"
        state["detail"] = msg
        return 5
    storage = json.loads(STATE.read_text(encoding="utf-8"))
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path=chromium_path(),
            headless=False,
            args=["--no-proxy-server", "--disable-blink-features=AutomationControlled"],
        )
        ctx = None
        page = None
        try:
            ctx = await browser.new_context(storage_state=storage, viewport={"width": 1700, "height": 1050})
            page = await ctx.new_page()
            await page.goto(SHORT_VIDEO_URL, wait_until="domcontentloaded", timeout=60000)
            await asyncio.sleep(8)
            cur_url = str(getattr(page, "url", "") or "")
            state["last_url"] = cur_url
            if _LOGIN_URL_RE.search(cur_url):
                msg = f"抖店登录已失效（跳转到登录页：{cur_url}），请重新扫码登录"
                emit(f"❌ {msg}")
                state["error_kind"] = "login"
                state["detail"] = msg
                return 5
            emit("1. 已打开抖店短视频运营")

            emit(f"2. 点「单独发视频」-> {await click_text(page, '单独发视频')}")
            await asyncio.sleep(6)
            # 弹层就绪标志用「上传视频」（稳定存在）；「小黄车设置」会因额度用完而消失
            ok = await wait_for_text(page, "上传视频", 45)
            if not ok:
                cur_url = str(getattr(page, "url", "") or "")
                state["last_url"] = cur_url
                if _LOGIN_URL_RE.search(cur_url):
                    msg = f"抖店登录已失效（跳转到登录页：{cur_url}），请重新扫码登录"
                    emit(f"❌ {msg}")
                    state["error_kind"] = "login"
                    state["detail"] = msg
                    return 5
                emit("   弹层未出现，重试点「单独发视频」")
                await click_text(page, "单独发视频")
                await asyncio.sleep(6)
                ok = await wait_for_text(page, "上传视频", 45)
            emit(f"   等发布弹层 -> {'ok' if ok else 'TIMEOUT'}")
            if not ok:
                cur_url = str(getattr(page, "url", "") or "")
                state["last_url"] = cur_url
                body_probe = ""
                try:
                    body_probe = (await page.locator("body").inner_text())[:400]
                except Exception:
                    pass
                if _LOGIN_URL_RE.search(cur_url) or _LOGIN_TEXT_RE.search(body_probe):
                    msg = "抖店登录已失效，请重新扫码登录"
                    emit(f"❌ {msg}")
                    state["error_kind"] = "login"
                    state["detail"] = msg
                    return 5
                msg = "发布弹层没打开，中止（平台可能响应变慢，稍后重试即可）"
                emit(f"❌ {msg}")
                state["error_kind"] = "network"
                state["detail"] = msg
                return 3
            await asyncio.sleep(2)

            if hangche:
                emit(f"3. 点「选择商品」-> {await click_text(page, '选择商品', exact=True)}")
                await asyncio.sleep(6)

                # 2026-12-01 实测：抖店把 CSS 框架类名前缀从 auxo- 换成了 aurora-，
                # `input.auxo-input-borderless` 已经是 0 个（弹层里的筛选框也不再是 borderless）。
                # 改成结构定位：从「查询」按钮往上找 input 最多的祖先（= 弹层），
                # 取其中第 2 个 placeholder=请输入 的输入框（第 1 个是商品名称，第 2 个是商品编号），
                # 打上 data-qw-gid 标记再填 —— 不依赖任何拼哈希的类名。
                marked = await _mark_goods_filter(page, timeout=40)
                if not marked:
                    emit("   重试点「选择商品」")
                    await click_text(page, "选择商品", exact=True)
                    await asyncio.sleep(8)
                    marked = await _mark_goods_filter(page, timeout=30)
                if not marked:
                    emit("❌ 未找到商品筛选输入框（抖店弹层结构可能又变了，需要重新探一次 DOM）")
                    try:
                        await page.screenshot(path=str(SHOT_DIR / "doudian_no_filter.png"))
                    except Exception:
                        pass
                    return 3
                fr, loc = await _frames_with(page, 'input[data-qw-gid="1"]', 1)
                if fr is None:
                    emit("❌ 商品编号输入框标记后取不到")
                    return 3
                await loc.first.scroll_into_view_if_needed(timeout=5000)
                await loc.first.fill(goods_id.strip())
                emit(f"4. 已填商品编号 {goods_id.strip()}")
                await asyncio.sleep(1)

                emit(f"5. 点「查询」-> {await click_text(page, '查询', exact=True)}")
                await asyncio.sleep(8)

                fr2, cards = await _frames_with(page, '[class*="activityCardBox"]')
                if fr2 is None:
                    fr2, cards = await _frames_with(page, "div.activityCardBox-VompdS")
                if fr2 is None:
                    emit("❌ 筛选后没有商品卡片（商品编号可能不存在）")
                    try:
                        await page.screenshot(path=str(SHOT_DIR / "doudian_no_goods.png"))
                    except Exception:
                        pass
                    return 4
                emit(f"6. 商品卡片命中 {await cards.count()} 个")
                # 勾选控件：<label class="aurora-radio-wrapper checkboxItem-zhhTRs"> 里同时挂了
                # 两个类（不是祖先-后代关系），所以不能用 `[class*=checkboxItem] [class*=radio-wrapper]`；
                # 旧写法 .auxo-radio-wrapper.checkboxItem-zhhTRs 也失效了（前缀改 aurora-）。
                radio = fr2.locator('label[class*="checkboxItem"]')
                if await radio.count() == 0:
                    radio = fr2.locator('[class*="checkboxItem"]')
                if await radio.count() == 0:
                    emit("❌ 没找到商品勾选控件")
                    return 4
                await radio.first.scroll_into_view_if_needed(timeout=5000)
                try:
                    await radio.first.click(timeout=15000)
                except Exception:
                    # 兜底：label 被遮挡时直接勾内部 radio
                    await radio.first.locator('input[type=radio]').first.check(force=True, timeout=10000)
                emit("7. 已勾选商品")
                await asyncio.sleep(4)
                body_txt = await page.locator("body").inner_text()
                emit(f"   面板状态: {'已选商品（1/1）' if '已选商品（1/1）' in body_txt else '已选数量待确认'}")

                emit(f"8. 点「确定」-> {await click_text(page, '确定', exact=True)}")
                await asyncio.sleep(8)

                fr3, loc3 = await _frames_with(page, "input[placeholder='请输入小黄车标题']")
                if fr3 is None:
                    emit("❌ 未找到小黄车标题输入框")
                    return 3
                await loc3.first.scroll_into_view_if_needed(timeout=5000)
                await loc3.first.fill(xhc_title)
                emit(f"9. 已填小黄车标题: {xhc_title}")
            else:
                r = await pick_radio_by_text(page, "非挂车短视频")
                emit(f"3. 切到「非挂车短视频」-> {r}")
                await asyncio.sleep(4)

            fr4, loc4 = await _frames_with(page, "input[type=file]")
            if fr4 is None:
                emit("❌ 未找到视频上传控件")
                return 3
            await loc4.first.set_input_files(video)
            emit(f"10. 已上传视频: {Path(video).name}")
            emit(f"    等上传完成 -> {await wait_upload_done(page)}")

            fr5, loc5 = await _frames_with(page, "input[placeholder='请输入标题']")
            if fr5 is None:
                emit("❌ 未找到标题输入框")
                return 3
            await loc5.first.scroll_into_view_if_needed(timeout=5000)
            await loc5.first.fill(title + ("\n" + desc if desc else ""))
            emit(f"11. 已填标题/描述: {title}")

            # --- 更多设置 ---
            # 自主声明的弹层是靠点「当前值文本」打开的，点标签「自主声明」不会开弹层。
            # 注意：打开弹层要点**当前显示的值**，不是目标值——目标值在弹层里还没渲染，
            # 直接找它是找不到的（2026-11-27 实测踩过：NOT_FOUND）。
            stmt_label = STATEMENTS.get(statement, statement)
            opened = "FAILED"
            for cand in ("无需添加自主声明",) + tuple(STATEMENTS.values()):
                r_open = await click_text(page, cand)
                if r_open != "FAILED":
                    opened = cand
                    break
                await asyncio.sleep(1)
            emit(f"12. 自主声明：打开弹层（当前值「{opened}」）-> {opened}")
            await asyncio.sleep(4)
            r = await pick_radio_by_text(page, stmt_label)
            emit(f"    选「{stmt_label}」-> {r}")
            await asyncio.sleep(2)
            r = await click_text(page, "确定", exact=True)
            emit(f"    点弹层「确定」-> {r}")
            await asyncio.sleep(4)

            if search_words:
                r = await fill_search_words(page, search_words)
                emit(f"13. 看后搜词 -> {r}")
            else:
                emit("13. 看后搜词：未指定，跳过")

            r = await set_publish_time(page, publish_time)
            emit(f"14. 发布时间（{publish_time}）-> {r}")

            await asyncio.sleep(4)
            # 表单比视口高：按区块锚点分三张截（挂车设置 / 描述 / 更多设置）
            tag_base = "publish" if publish else "dryrun"
            for name, anchor in (("goods", "小黄车设置"), ("desc", "作品描述"), ("more", "更多设置")):
                ok = await scroll_to_text(page, anchor)
                await asyncio.sleep(2)
                shot = SHOT_DIR / f"doudian_hangche_{tag_base}_{name}.png"
                await page.screenshot(path=str(shot))
                emit(f"15. 截图({name}, 锚点命中={ok}): {shot}")

            if publish:
                click_status, _click_detail = await _click_final_publish_once(page, emit, state)
                if click_status == "NOT_FOUND":
                    return 6
                if click_status == "AMBIGUOUS":
                    return 7
                if click_status in ("SCAN_ERROR", "DRIFTED"):
                    return 8
                if click_status != "CLICKED":
                    try:
                        await page.screenshot(path=str(SHOT_DIR / "doudian_hangche_submit_unknown.png"))
                    except Exception:
                        pass
                    return 9
                await asyncio.sleep(10)
                await page.screenshot(path=str(SHOT_DIR / "doudian_hangche_after_publish.png"))
            else:
                emit("16. dry-run：未点击「发布」，不消耗挂车额度")

            return 0
        except Exception as e:
            import traceback

            err_text = f"{type(e).__name__}: {str(e)[:300]}"
            cur_url = str(getattr(page, "url", "") or "") if page is not None else ""
            if cur_url:
                state["last_url"] = cur_url
            emit("❌ 异常: " + err_text)
            emit(traceback.format_exc()[-1200:])
            if state.get("submit_attempted"):
                state["error_kind"] = "submit_unknown"
                state["detail"] = f"已尝试点击发布后异常：{err_text[:200]}"
            elif _LOGIN_URL_RE.search(cur_url) or _LOGIN_TEXT_RE.search(err_text):
                state["error_kind"] = "login"
                state["detail"] = err_text[:200]
            elif isinstance(e, (TimeoutError, ConnectionError)) or _NET_ERR_RE.search(err_text):
                state["error_kind"] = "network"
                state["detail"] = err_text[:200]
            else:
                state["error_kind"] = "business"
                state["detail"] = err_text[:200]
            try:
                if page is not None:
                    await page.screenshot(path=str(SHOT_DIR / "doudian_hangche_error.png"))
            except Exception:
                pass
            return 9
        finally:
            try:
                if ctx is not None:
                    await ctx.close()
            finally:
                await browser.close()


def publish_sync(**kw) -> dict:
    """同步包装，供 executor 调用。返回 {ok, rc, log, submit_attempted, error_kind, detail}。"""
    state: dict = {
        "submit_attempted": False,
        "error_kind": "",
        "detail": "",
        "last_url": "",
    }
    call_kw = dict(kw)
    try:
        params = inspect.signature(run).parameters
        if "_state" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            call_kw["_state"] = state
    except (TypeError, ValueError):
        pass
    rc = asyncio.run(run(**call_kw))
    submit_attempted = bool(state.get("submit_attempted", False))
    log_text = "\n".join(_OUT)
    if not log_text and LOG.is_file():
        try:
            log_text = LOG.read_text(encoding="utf-8", errors="replace")[-3000:]
        except OSError:
            log_text = ""
    error_kind = _classify_error_kind(
        rc=rc,
        submit_attempted=submit_attempted,
        url=str(state.get("last_url") or ""),
        text=f"{state.get('detail') or ''}\n{log_text}",
        explicit_kind=str(state.get("error_kind") or ""),
    )
    detail = ""
    if rc != 0:
        detail = str(state.get("detail") or "").strip()
        if not detail:
            errs = [ln.lstrip("❌ ").strip() for ln in log_text.splitlines() if ln.strip().startswith("❌")]
            detail = errs[-1][:220] if errs else f"抖店发布器返回码 {rc}"
    return {
        "ok": rc == 0,
        "rc": rc,
        "log": str(LOG),
        "submit_attempted": submit_attempted,
        "error_kind": error_kind,
        "detail": detail,
    }


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--video", required=True)
    ap.add_argument("--goods-id", default="")
    ap.add_argument("--xhc-title", default="")
    ap.add_argument("--title", required=True)
    ap.add_argument("--desc", default="")
    ap.add_argument("--publish", action="store_true")
    ap.add_argument("--publish-time", default="立即", help="立即 | YYYY-MM-DD HH:MM")
    # 2026-11-27：默认改为「内容由AI生成」。
    # 抖音 4月/7.8 新规口径是「内容里只要有 AI 参与（画面/文案/配音/剪辑任一）就要主动声明」，
    # 文字形式（AI 写文案）同样覆盖；漏标会扣健康分→限制挂车权限并冻结带货收益。
    # 抖店声明弹层只有 6 个选项，没有「AI辅助创作」，所以实拍画面+AI文案只能选「内容由AI生成」。
    ap.add_argument("--statement", default="ai", choices=list(STATEMENTS))
    ap.add_argument("--search-words", default="", help="逗号分隔，最多 3 个")
    a = ap.parse_args()
    words = [w.strip() for w in a.search_words.replace("，", ",").split(",") if w.strip()]
    return asyncio.run(
        run(a.video, a.goods_id, a.xhc_title, a.title, a.desc, a.publish,
            a.publish_time, a.statement, words)
    )


if __name__ == "__main__":
    sys.exit(main())
