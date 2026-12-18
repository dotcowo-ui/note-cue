"""看板日历页（周时间线 / 日程）的常量。

页面不允许内联样式，日历块只能用预定义的 CSS class 定位：一天在网格里切成固定的格，
块的起始格、跨度、并排的车道都落在 ``static/css/calendar.css`` 里写好的 class 上。
这里的数字改了，``calendar.css`` 里对应的 class 全集也要一起改（测试会核对）。
"""

from note_cue.consts.agenda_consts import MINUTES_PER_HOUR
from note_cue.consts.item_consts import ItemCategory

MINUTES_PER_SLOT = 30
"""网格一格代表的分钟数。"""
GRID_START_HOUR = 7
"""网格从几点开始显示；更早的事务夹到顶部边缘。"""
GRID_END_HOUR = 23
"""网格显示到几点（不含）；更晚的事务夹到底部边缘。"""
SLOT_COUNT = (GRID_END_HOUR - GRID_START_HOUR) * MINUTES_PER_HOUR // MINUTES_PER_SLOT
"""网格的总格数，即 ``.slot-start-1`` … ``.slot-start-{SLOT_COUNT}`` 的个数。"""
MAX_SLOT_SPAN = 4
"""``.slot-span-N`` 的最大 N；更长的块截断到这么多格（当前事务固定 1 小时，只用到 2 格）。"""
MAX_LANES = 4
"""同一天时间重叠的块最多并排几列；更多的块轮流挤进已有的列。"""
LANE_GRID_COLUMNS = 12
"""每一天的列再切成 12 个小列（1、2、3、4 的公倍数），并排的块按车道占其中一段。"""
LATE_COLUMN_START = 6
"""从周六起（第 6 列）卡片向左弹出，避免超出网格右边缘。"""

MIN_CALENDAR_YEAR = 2000
"""``date`` 参数允许的最早年份；更早的日期返回 400，翻页链接也不再往前。"""
MAX_CALENDAR_YEAR = 2099
"""``date`` 参数允许的最晚年份。"""

HEATMAP_MAX_LEVEL = 3
"""热力条一天的事务数分档上限：1、2、3 件及以上分别对应 ``.heat-level-1`` … ``-3``。"""

LEGEND_CATEGORIES: tuple[ItemCategory, ...] = (
    ItemCategory.DEADLINE,
    ItemCategory.MEETING,
    ItemCategory.EXAM,
    ItemCategory.ACTIVITY,
)
"""页头图例里展示的四个主要分类。"""

MONTH_RANGE_SAME_YEAR_FORMAT = "{year}年{month}月 – {end_month}月"
"""一周跨两个月时的标题，如「2026年11月 – 12月」。"""
MONTH_RANGE_CROSS_YEAR_FORMAT = "{year}年{month}月 – {end_year}年{end_month}月"
WEEK_RANGE_FORMAT = "{month}月{day}日 – {end_month}月{end_day}日"
HEATMAP_WEEK_FORMAT = "{month}月{day}日 – {end_day}"
"""热力条每周的标签，如「12月14日 – 20」。"""
HEATMAP_WEEK_CROSS_MONTH_FORMAT = "{month}月{day}日 – {end_month}月{end_day}日"
WEEKDAY_HEADER_FORMAT = "周{weekday}"
TIME_RANGE_FORMAT = "{start} – {end}"
