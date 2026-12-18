"""时间工具：毫秒时间戳与本地时区之间的换算。"""

import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from note_cue.consts.time_consts import DAY_KEY_FORMAT, MAX_LOCAL_YEAR, MILLIS_PER_SECOND, MIN_LOCAL_YEAR

MIN_LOCAL_MILLIS = int(datetime(MIN_LOCAL_YEAR, 1, 1, tzinfo=UTC).timestamp() * MILLIS_PER_SECOND)
"""能安全换算成本地时间的最小时间戳；留出一年余量，任何时区加减偏移都不会越过 ``datetime`` 的年份下限。"""
MAX_LOCAL_MILLIS = int(datetime(MAX_LOCAL_YEAR, 12, 31, tzinfo=UTC).timestamp() * MILLIS_PER_SECOND)
"""能安全换算成本地时间的最大时间戳；同样留出余量。"""


def now_millis() -> int:
    """当前时间，毫秒时间戳。"""
    return int(time.time() * MILLIS_PER_SECOND)


def is_displayable(millis: int) -> bool:
    """时间戳是否落在能正常换算与显示的范围内。

    库里可能有早年模型给出的离谱时间（如 ``0001-01-01``）；显示层遇到范围外的值应显示占位符。
    """
    return MIN_LOCAL_MILLIS <= millis <= MAX_LOCAL_MILLIS


def to_local(millis: int, tz: ZoneInfo) -> datetime:
    """毫秒时间戳转为指定时区的 datetime。

    范围外的值（见 ``is_displayable``）先收拢到边界再换算，保证不抛异常：
    日期计算、排序等调用点照常工作，只是结果落在边界上；需要给人看的地方应先用 ``is_displayable`` 判断。
    """
    clamped = min(max(millis, MIN_LOCAL_MILLIS), MAX_LOCAL_MILLIS)
    return datetime.fromtimestamp(clamped / MILLIS_PER_SECOND, tz)


def format_local(millis: int | None, tz: ZoneInfo, fmt: str, placeholder: str) -> str:
    """把时间戳格式化为本地时间文本；None 或超出可显示范围时返回占位符。

    Args:
        millis: 毫秒时间戳。
        tz: 本地时区。
        fmt: ``strftime`` 格式。
        placeholder: 没有时间或时间异常时显示的文本。
    """
    if millis is None or not is_displayable(millis):
        return placeholder
    return to_local(millis, tz).strftime(fmt)


def from_local(value: datetime, tz: ZoneInfo) -> int:
    """datetime 转为毫秒时间戳；不带时区的 datetime 视为 ``tz`` 本地时间。"""
    aware = value if value.tzinfo else value.replace(tzinfo=tz)
    return int(aware.timestamp() * MILLIS_PER_SECOND)


def day_key(millis: int, tz: ZoneInfo) -> str:
    """毫秒时间戳所在的本地日期，如 ``20261211``。"""
    return to_local(millis, tz).strftime(DAY_KEY_FORMAT)
