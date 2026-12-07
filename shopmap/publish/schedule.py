# -*- coding: utf-8 -*-
"""光合「每天 N 条」批量定时排期。

需求（2026-12-01）：光合平台每天发 25 条，从 07:00 到 19:00，每 30 分钟一条。
需求（2026-12-04）：条数不再卡 25 —— 时间轴固定 07:00 起每 30 分钟一条，
结束时间由条数推出来（30 条 → 21:30，40 条 → 次日 02:30）。
导入文件夹后，按主表「排序」升序把时间点依次分配给前 N 行，写进「定时发布」列；
③ 发布执行时读的就是这一列（mpau 侧转成 --schedule）。

平台限制（实测）：
- 光合**不支持当天定时**（当天的时间选择器整列 disabled，值会被重置成 00:00），
  所以首日最早只能是「明天」。
- 抖店挂车支持未来 2 小时 ~ 14 天。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

TZ8 = timezone(timedelta(hours=8))

SLOT_START = time(7, 0)      # 第一条固定 07:00
SLOT_STEP_MIN = 30           # 每 30 分钟一条
PER_DAY = 25                 # 默认每日 25 条
# 条数不再卡死 25：时间轴固定 07:00 起每 30 分钟一条，结束时间由条数算出来，
# 超过当天 24:00 就自然顺延到次日（光合允许选未来任意时刻，跨天没问题）。
MAX_PER_DAY = 96             # 上限只防手滑（96 条 = 两天），不再是业务限制
DAY_LIMIT = MAX_PER_DAY      # 旧名字保留，避免老调用点炸


def range_text(per_day: int = PER_DAY) -> str:
    """给界面看的时间窗说明：按条数算出结束时间。"""
    if per_day <= 0:
        return f"{SLOT_START.strftime('%H:%M')} 起，每 {SLOT_STEP_MIN} 分钟一条"
    minutes = SLOT_START.hour * 60 + SLOT_START.minute + SLOT_STEP_MIN * (per_day - 1)
    day, rest = divmod(minutes, 24 * 60)
    end = f"{rest // 60:02d}:{rest % 60:02d}"
    if day == 0:
        where = end
    elif day == 1:
        where = f"次日 {end}"
    else:
        where = f"{day} 天后 {end}"
    return (f"{SLOT_START.strftime('%H:%M')} 起，每 {SLOT_STEP_MIN} 分钟一条，"
            f"到 {where}（{per_day} 条）")


RANGE_TEXT = range_text(PER_DAY)


class ScheduleError(Exception):
    pass


def review_date(value: str | None = None) -> date:
    """首日：默认明天（光合不支持当天）。传进来的日期若早于明天会被顶到明天。"""
    today = datetime.now(TZ8).date()
    earliest = today + timedelta(days=1)
    if not value:
        return earliest
    try:
        d = datetime.strptime(value.strip()[:10], "%Y-%m-%d").date()
    except ValueError as exc:
        raise ScheduleError(f"首日格式不对（要 YYYY-MM-DD）：{value!r}") from exc
    return max(d, earliest)


def slots(base_date: date, per_day: int) -> list[datetime]:
    """生成 per_day 个时间点（首日 07:00 起，每 30 分钟一条，跨天自动顺延）。"""
    if per_day <= 0:
        raise ScheduleError("每日条数必须大于 0")
    if per_day > MAX_PER_DAY:
        raise ScheduleError(f"每日 {per_day} 条太多了（上限 {MAX_PER_DAY} 条），请分开几天排")
    base = datetime.combine(base_date, SLOT_START).replace(tzinfo=TZ8)
    return [base + timedelta(minutes=SLOT_STEP_MIN * i) for i in range(per_day)]


def to_ms(dt: datetime) -> int:
    """日期列要毫秒时间戳（实测 date 字段不接受 'YYYY-MM-DD HH:MM' 字符串）。"""
    return int(dt.timestamp() * 1000)


def fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M")


def plan(items: list[tuple[str, str, str]], base_date: date, per_day: int
         ) -> list[dict]:
    """把时间点分配给行。

    items: [(recordId, 排序, 款号或标题)]，**调用方负责已按排序升序排好**。
    返回 [{"recordId", "排序", "标签", "when": datetime, "ms": int, "text": "..."}]
    """
    if len(items) < per_day:
        raise ScheduleError(f"只有 {len(items)} 行可排期，每日要 {per_day} 条")
    out = []
    for (rid, sort, label), when in zip(items[:per_day], slots(base_date, per_day)):
        out.append({"recordId": rid, "排序": sort, "标签": label,
                    "when": when, "ms": to_ms(when), "text": fmt(when)})
    return out


def summary(rows: list[dict]) -> str:
    if not rows:
        return "（空）"
    return (f"{len(rows)} 条：{rows[0]['text']} → {rows[-1]['text']}"
            f"（每 {SLOT_STEP_MIN} 分钟一条）")