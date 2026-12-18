"""看板日历页：某一周（或从某天起的日程）里的事务，以及待确认面板。

与 ``calendar_service``（生成 ICS 订阅）不同，这里服务的是看板自己的日历页。
"""

from dataclasses import dataclass
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from note_cue.clock import from_local, now_millis, to_local
from note_cue.consts.item_consts import ACTIVE_STATUSES, ItemStatus
from note_cue.consts.web_consts import DAYS_PER_WEEK, MAX_AGENDA_ITEMS, MAX_CALENDAR_ITEMS, CalendarView
from note_cue.dao import group_dao, item_dao
from note_cue.dao.database import SessionFactory
from note_cue.service.agenda import ItemView, build_view, local_midnight, week_of


@dataclass(frozen=True, slots=True)
class CalendarPage:
    """日历页的数据。"""

    view: CalendarView
    today: date
    days: list[date]
    """当前显示的七天，周一到周日。"""
    views: list[ItemView]
    """时间（或改期前的原定时间）落在这七天里的事务。"""
    pending: list[ItemView]
    """右侧面板：全部待确认事务，不限于这一周。"""
    previous_day: date
    """「上一周」链接指向的日期。"""
    next_day: date
    """「下一周」链接指向的日期。"""


class CalendarViewService:
    """日历页服务。"""

    def __init__(self, session_factory: SessionFactory, tz: ZoneInfo) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            tz: 本地时区。
        """
        self._session_factory = session_factory
        self._tz = tz

    async def page(self, view: CalendarView, anchor: date | None, *, is_showing_ignored: bool) -> CalendarPage:
        """载入 ``anchor`` 所在那一周的事务。

        Args:
            view: 周视图或日程视图。
            anchor: 这一周里的任意一天；None 表示今天。
            is_showing_ignored: 是否也显示已忽略的事务。

        Raises:
            DAOError: 查询失败。
        """
        now = now_millis()
        today = to_local(now, self._tz).date()
        days = week_of(anchor or today)
        range_start = from_local(local_midnight(days[0], self._tz), self._tz)
        range_end = from_local(local_midnight(days[-1] + timedelta(days=1), self._tz), self._tz)
        statuses = (*ACTIVE_STATUSES, ItemStatus.IGNORED) if is_showing_ignored else ACTIVE_STATUSES
        async with self._session_factory() as session:
            items = await item_dao.list_timed_between(session, range_start, range_end, statuses, MAX_CALENDAR_ITEMS)
            active = await item_dao.list_active(session, MAX_AGENDA_ITEMS)
            labels = await group_dao.get_group_labels(session)
        pending = [item for item in active if item.status == ItemStatus.PENDING]
        return CalendarPage(
            view=view,
            today=today,
            days=days,
            views=[build_view(item, now, self._tz, labels) for item in items],
            pending=[build_view(item, now, self._tz, labels) for item in pending],
            previous_day=days[0] - timedelta(days=DAYS_PER_WEEK),
            next_day=days[0] + timedelta(days=DAYS_PER_WEEK),
        )
