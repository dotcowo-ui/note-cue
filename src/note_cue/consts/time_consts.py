"""时间换算常量。全项目时间戳统一为毫秒整数。"""

MILLIS_PER_SECOND = 1000
MILLIS_PER_MINUTE = 60 * MILLIS_PER_SECOND
MILLIS_PER_HOUR = 60 * MILLIS_PER_MINUTE
MILLIS_PER_DAY = 24 * MILLIS_PER_HOUR
DEFAULT_TIMEZONE = "Asia/Shanghai"
DAY_KEY_FORMAT = "%Y%m%d"
LLM_DATETIME_FORMAT = "%Y-%m-%d %H:%M"
MIN_LOCAL_YEAR = 2
"""能安全换算的最早年份（``datetime`` 下限是 1 年，留一年余量给时区偏移）。"""
MAX_LOCAL_YEAR = 9998
"""能安全换算的最晚年份（``datetime`` 上限是 9999 年，留一年余量给时区偏移）。"""
