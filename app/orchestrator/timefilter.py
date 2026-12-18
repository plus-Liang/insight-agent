"""D-404：把"上个月 / 最近一周"这类时间短语变成时间窗（v1 只支持有限说法，不猜）。

支持（按优先级匹配，命中第一个就返回）：
- 最近 N 天 / 最近 N 日
- 最近 N 周 / 最近 N 个星期
- 最近 N 个月（按日历月回退）
- 今天 / 昨天 / 本周 / 上周 / 本月 / 上个月

N 支持阿拉伯数字和中文数量词（一、两、三……十二），越界按上限截断。
口径：窗口右端一律是"现在"（`now`），左端按自然日/自然周/自然月计算；
时区固定 +08:00（产品统一 Asia/Shanghai，无夏令时）。解析不出 → 返回 None（不做过滤）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

#: 产品统一按 Asia/Shanghai 口径；用固定 +08:00（该时区当前无夏令时），
#: 避免依赖系统 tzdata（本机 Python 与容器都可能没有装）。
TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")

_CN_DIGITS = {
    "一": 1, "两": 2, "二": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_COUNT = r"(\d{1,3}|[一二两三四五六七八九十]{1,3})"


@dataclass(frozen=True)
class TimeWindow:
    """闭开区间 [start, end)，label 用于日志与提示文案。"""

    start: datetime
    end: datetime
    label: str

    def contains(self, moment: datetime) -> bool:
        return self.start <= moment < self.end


def _day_start(moment: datetime) -> datetime:
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def _month_start(moment: datetime) -> datetime:
    return moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _shift_months(moment: datetime, months: int) -> datetime:
    month_index = moment.month - 1 + months
    year = moment.year + month_index // 12
    month = month_index % 12 + 1
    return moment.replace(year=year, month=month, day=1,
                          hour=0, minute=0, second=0, microsecond=0)


def _week_start(moment: datetime) -> datetime:
    """本周一 00:00（Python weekday: 周一=0）。"""
    day = _day_start(moment)
    return day - timedelta(days=day.weekday())


def _count(raw: str) -> int | None:
    """把 "3" / "两" / "十二" 这类数量词转成整数；解析不了返回 None。"""
    if raw.isdigit():
        return int(raw)
    if raw == "十":
        return 10
    if "十" in raw:
        head, _, tail = raw.partition("十")
        tens = _CN_DIGITS.get(head) if head else 1
        ones = _CN_DIGITS.get(tail, 0) if tail else 0
        if tens is None:
            return None
        return tens * 10 + ones
    return _CN_DIGITS.get(raw)


def parse_time_window(question: str, now: datetime | None = None) -> TimeWindow | None:
    """解析问题里的时间短语；没有可识别的时间短语 → None。"""
    text = question or ""
    current = (now or datetime.now(TZ)).astimezone(TZ)

    match = re.search(r"最近\s*" + _COUNT + r"\s*(天|日)", text)
    if match:
        count = _count(match.group(1))
        if count:
            days = max(1, min(365, count))
            return TimeWindow(current - timedelta(days=days), current, f"最近{days}天")

    match = re.search(r"最近\s*" + _COUNT + r"\s*(周|个星期|星期)", text)
    if match:
        count = _count(match.group(1))
        if count:
            weeks = max(1, min(52, count))
            return TimeWindow(current - timedelta(weeks=weeks), current, f"最近{weeks}周")

    match = re.search(r"最近\s*" + _COUNT + r"\s*个?月", text)
    if match:
        count = _count(match.group(1))
        if count:
            months = max(1, min(24, count))
            return TimeWindow(_shift_months(current, -months), current, f"最近{months}个月")

    if "上个月" in text or "上月" in text:
        return TimeWindow(_shift_months(current, -1), _month_start(current), "上个月")

    if "这个月" in text or "本月" in text:
        return TimeWindow(_month_start(current), current, "本月")

    if "上周" in text:
        this_week = _week_start(current)
        return TimeWindow(this_week - timedelta(days=7), this_week, "上周")

    if "本周" in text or "这周" in text:
        return TimeWindow(_week_start(current), current, "本周")

    if "昨天" in text:
        start = _day_start(current) - timedelta(days=1)
        return TimeWindow(start, start + timedelta(days=1), "昨天")

    if "今天" in text or "今日" in text:
        return TimeWindow(_day_start(current), current, "今天")

    return None


def parse_iso_moment(value: object) -> datetime | None:
    """解析 A 返回的 ISO-8601（`2026-12-17T12:00:00Z` / `+08:00`）；失败返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ)
    return parsed.astimezone(TZ)

_TIME_PHRASE_PATTERNS = (
    r"最近\s*(?:\d{1,3}|[一二两三四五六七八九十]{1,3})\s*(?:天|日|周|个星期|星期|个?月)",
    r"上个月|上月|这个月|本月|上周|本周|这周|昨天|今天|今日",
)


def strip_time_phrase(text: str) -> str:
    """去掉问题里的时间短语（时间已由检索过滤处理，别让模型再纠结"上个月"）。

    "上个月那个联调进展到哪一步？" -> "那个联调进展到哪一步？"
    去完为空（例如问题只有"上个月"）时原样返回，避免把问题掏空。
    """
    original = text or ""
    cleaned = original
    for pattern in _TIME_PHRASE_PATTERNS:
        cleaned = re.sub(pattern, "", cleaned)
    cleaned = re.sub(r"[，,、]?\s*([？?。.!！]|$)", r"\1", cleaned)
    cleaned = cleaned.strip(" ，,、")
    return cleaned if cleaned.strip() else original
