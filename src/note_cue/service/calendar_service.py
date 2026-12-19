"""ICS 日历订阅：已确认或高置信度的事务生成日程。"""

from datetime import timedelta
from zoneinfo import ZoneInfo

from icalendar import Calendar, Event

from note_cue.clock import to_local
from note_cue.consts.calendar_consts import (
    CALENDAR_NAME,
    CALENDAR_PRODUCT_ID,
    CALENDAR_UID_TEMPLATE,
    CALENDAR_VERSION,
    DEADLINE_DURATION_MINUTES,
    DEADLINE_SUMMARY_PREFIX,
    EVENT_DURATION_MINUTES,
    CalendarSyncState,
)
from note_cue.consts.item_consts import CALENDAR_CONFIDENCE_THRESHOLD, ItemStatus
from note_cue.dao import item_dao
from note_cue.dao.database import SessionFactory
from note_cue.model.orm import NoticeItem
from note_cue.service.notify_service import format_item


def build_event(item: NoticeItem, tz: ZoneInfo) -> Event:
    """把事务转为日程：有开始时间按开始时间排 1 小时；只有截止时间则在截止时刻排 30 分钟并加前缀。"""
    is_deadline_only = item.start_at is None
    anchor = item.deadline_at if is_deadline_only else item.start_at
    start = to_local(anchor, tz)
    duration = DEADLINE_DURATION_MINUTES if is_deadline_only else EVENT_DURATION_MINUTES
    event = Event()
    event.add("uid", CALENDAR_UID_TEMPLATE.format(item_id=item.id))
    event.add("summary", (DEADLINE_SUMMARY_PREFIX if is_deadline_only else "") + item.title)
    event.add("dtstart", start)
    event.add("dtend", start + timedelta(minutes=duration))
    event.add("dtstamp", to_local(item.gmt_modified, tz))
    event.add("description", format_item(item, tz))
    if item.location:
        event.add("location", item.location)
    return event


class CalendarService:
    """日历服务。"""

    def __init__(self, session_factory: SessionFactory, tz: ZoneInfo) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            tz: 日程所用时区。
        """
        self._session_factory = session_factory
        self._tz = tz

    async def sync_state(self, item: NoticeItem, *, is_feed_configured: bool) -> CalendarSyncState:
        """这条事务在 ICS 订阅里的情况（详情页「日历」卡片）。

        会不会导出由 ``item_dao.is_calendar_item`` 判定，与 ``build_ics`` 用同一个条件；
        不导出时再按状态、时间给出原因，只用于展示。

        Args:
            item: 事务。
            is_feed_configured: 是否配置了日历订阅 token；没配置时订阅地址不可用，一律不算同步。

        Raises:
            DAOError: 查询失败。
        """
        if not is_feed_configured:
            return CalendarSyncState.NO_FEED
        async with self._session_factory() as session:
            is_exported = await item_dao.is_calendar_item(session, item.id, CALENDAR_CONFIDENCE_THRESHOLD)
        if is_exported:
            return CalendarSyncState.SYNCED
        if item.start_at is None and item.deadline_at is None:
            return CalendarSyncState.NO_TIME
        if item.status == ItemStatus.IGNORED:
            return CalendarSyncState.IGNORED
        if item.status == ItemStatus.EXPIRED:
            return CalendarSyncState.EXPIRED
        return CalendarSyncState.UNCONFIRMED

    async def build_ics(self) -> bytes:
        """生成完整的 ICS 文件内容。

        Raises:
            DAOError: 查询失败。
        """
        async with self._session_factory() as session:
            items = await item_dao.list_calendar_items(session, CALENDAR_CONFIDENCE_THRESHOLD)
        calendar = Calendar()
        calendar.add("prodid", CALENDAR_PRODUCT_ID)
        calendar.add("version", CALENDAR_VERSION)
        calendar.add("x-wr-calname", CALENDAR_NAME)
        calendar.add("x-wr-timezone", str(self._tz))
        for item in sorted(items, key=lambda value: value.id):
            calendar.add_component(build_event(item, self._tz))
        return calendar.to_ical()
