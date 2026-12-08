"""确定性的中文时间解析：把「周三」「下周三」「周五晚八点」解析成绝对时间。

不联网、不依赖第三方库；基准时间由调用方传入，便于测试与复现。
输出是本地时间（服务器时区）的 ISO 8601 字符串，例如 2026-12-11T20:00:00。
只认「带日期」的表述：单独的「八点」「一点」不解析，避免把「有一点想法」误当成时间。
"""

import re
from datetime import datetime, timedelta

CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
WEEKDAYS = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
RELATIVE_DAYS = {"今天": 0, "今日": 0, "明天": 1, "明日": 1, "后天": 2, "大后天": 3}
EVENING_WORDS = ("今晚", "今夜")
# 出现时段但没写钟点时使用的默认钟点
PERIOD_HOURS = {"凌晨": 6, "清晨": 7, "早上": 8, "早晨": 8, "上午": 9, "中午": 12,
                "下午": 15, "傍晚": 18, "晚上": 20, "夜里": 20, "夜间": 20, "晚": 20}
# 这些时段里的钟点若小于 12，需要加 12（晚八点 = 20:00）
AFTERNOON = ("下午", "傍晚", "晚上", "夜里", "夜间", "晚", "中午")
DEFAULT_HOUR = 9  # 只给了日期、没给钟点时的默认提醒钟点

_NUMBER = r"\d{1,2}|[零一二两三四五六七八九十]{1,3}"
DATE_RE = re.compile(
    r"(?P<relative>今天|今日|明天|明日|后天|大后天|今晚|今夜)"
    r"|(?P<week_prefix>下下|下|这|本|上)?(?:周|星期|礼拜)(?P<weekday>[一二三四五六日天])"
    rf"|(?P<month>{_NUMBER})月(?P<day>{_NUMBER})[日号]"
    rf"|(?P<day_only>{_NUMBER})[日号]"
)
PERIOD_RE = re.compile(r"\s*(?P<period>凌晨|清晨|早上|早晨|上午|中午|下午|傍晚|晚上|夜里|夜间|晚)\s*")
CLOCK_RE = re.compile(rf"\s*(?P<hour>{_NUMBER})\s*(?:点|时)"
                      rf"(?:\s*(?P<minute>半|一刻|三刻|整|{_NUMBER})\s*分?)?")


def to_iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


def from_iso(text):
    return datetime.fromisoformat(text)


def as_datetime(now=None):
    """把基准时间统一成 datetime：None 取当前时间，数字按 epoch 秒处理。"""
    if now is None:
        return datetime.now()
    if isinstance(now, datetime):
        return now
    return datetime.fromtimestamp(float(now))


def find_time(text):
    """返回 (时间表述原文, 起, 止)；找不到返回 None。"""
    text = text or ""
    for match in DATE_RE.finditer(text):
        end = match.end()
        period = PERIOD_RE.match(text, end)
        if period:
            end = period.end()
        clock = CLOCK_RE.match(text, end)
        if clock:
            end = clock.end()
        return text[match.start():end], match.start(), end
    return None


def parse_time(text, now=None):
    """把文本里的中文时间解析成 ISO 8601 本地时间；解析不出返回 None。"""
    found = find_time(text)
    if not found:
        return None
    return _resolve(found[0], as_datetime(now))


def _resolve(expression, now):
    date = DATE_RE.match(expression)
    if not date:
        return None
    rest = expression[date.end():]
    period_match = PERIOD_RE.match(rest)
    period = period_match.group("period") if period_match else None
    if period_match:
        rest = rest[period_match.end():]
    clock = CLOCK_RE.match(rest)
    hour = _to_int(clock.group("hour")) if clock else None
    minute = _to_minute(clock.group("minute")) if clock else 0
    word = date.group("relative")
    if period is None and word in EVENING_WORDS:
        period = "晚上"
    if hour is None:
        hour = PERIOD_HOURS.get(period, DEFAULT_HOUR)
    elif hour < 12 and period in AFTERNOON:
        hour += 12
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        return None
    moment = _resolve_date(date, hour, minute, now)
    return to_iso(moment) if moment else None


def _resolve_date(date, hour, minute, now):
    groups = date.groupdict()
    if groups["relative"]:
        word = groups["relative"]
        offset = RELATIVE_DAYS.get(word, 0)
        return (now + timedelta(days=offset)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    if groups["weekday"]:
        monday = (now - timedelta(days=now.weekday())).replace(hour=hour, minute=minute, second=0, microsecond=0)
        prefix = groups["week_prefix"]
        shift = {"下": 7, "下下": 14, "上": -7}.get(prefix, 0)
        moment = monday + timedelta(days=shift + WEEKDAYS[groups["weekday"]])
        if prefix is None and moment < now:
            moment += timedelta(days=7)  # 不带前缀时取最近一次还没过去的
        return moment
    if groups["month"]:
        month, day = _to_int(groups["month"]), _to_int(groups["day"])
        if month is None or day is None:
            return None
        moment = _safe(now.year, month, day, hour, minute)
        if moment and moment < now:
            moment = _safe(now.year + 1, month, day, hour, minute)
        return moment
    if groups["day_only"]:
        day = _to_int(groups["day_only"])
        if day is None:
            return None
        year, month = now.year, now.month
        moment = _safe(year, month, day, hour, minute)
        if moment and moment < now:
            if month == 12:
                year, month = year + 1, 1
            else:
                month += 1
            moment = _safe(year, month, day, hour, minute)
        return moment
    return None


def _safe(year, month, day, hour, minute):
    try:
        return datetime(year, month, day, hour, minute)
    except ValueError:
        return None


def _to_int(text):
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if "十" in text:
        head, _, tail = text.partition("十")
        if (head and head not in CN_DIGITS) or (tail and tail not in CN_DIGITS):
            return None
        return (CN_DIGITS[head] if head else 1) * 10 + (CN_DIGITS[tail] if tail else 0)
    if all(char in CN_DIGITS for char in text):
        value = 0
        for char in text:
            value = value * 10 + CN_DIGITS[char]
        return value
    return None


def _to_minute(text):
    if not text:
        return 0
    if text == "半":
        return 30
    if text == "一刻":
        return 15
    if text == "三刻":
        return 45
    if text == "整":
        return 0
    value = _to_int(text)
    return value if value is not None and 0 <= value <= 59 else 0
