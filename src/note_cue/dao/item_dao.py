"""notice_item / item_source 表数据访问。"""

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import ColumnElement, Select, and_, case, exists, func, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from note_cue.consts.item_consts import ACTIVE_STATUSES, ItemStatus
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.web_consts import ItemSortField
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import Feedback, ItemSource, NoticeItem, RawMessage

SORT_COLUMNS = {
    ItemSortField.CREATED: (NoticeItem.gmt_create.desc(),),
    # SQLite 升序时 NULL 在前：按时间排序时先按「是否没有时间」排，无时间的放最后
    ItemSortField.START: (NoticeItem.start_at.is_(None), NoticeItem.start_at.asc()),
    ItemSortField.DEADLINE: (NoticeItem.deadline_at.is_(None), NoticeItem.deadline_at.asc()),
}
"""各排序方式的 ORDER BY 表达式；同序时再按 id 新的在前。"""


@dataclass(frozen=True, slots=True)
class ItemQuery:
    """事务列表查询条件（Query 对象）。分页参数由 Web 层校验上限。"""

    statuses: tuple[ItemStatus, ...]
    """只看这些状态；空元组表示不限。"""
    sort: ItemSortField
    page: int
    page_size: int


@wrap_dao_errors
async def insert_item(session: AsyncSession, item: NoticeItem) -> NoticeItem:
    """新增事务并刷新出 id（调用方负责提交）。"""
    session.add(item)
    await session.flush()
    return item


@wrap_dao_errors
async def add_sources(session: AsyncSession, item_id: int, raw_message_ids: Sequence[int], now: int) -> None:
    """关联来源消息；已关联的跳过。"""
    statement = select(ItemSource.raw_message_id).where(ItemSource.item_id == item_id)
    existing = set(await session.scalars(statement))
    for raw_message_id in dict.fromkeys(raw_message_ids):
        if raw_message_id not in existing:
            session.add(ItemSource(item_id=item_id, raw_message_id=raw_message_id, gmt_create=now))


@wrap_dao_errors
async def get_item(session: AsyncSession, item_id: int) -> NoticeItem | None:
    """按 id 查询事务。"""
    return await session.get(NoticeItem, item_id)


@wrap_dao_errors
async def get_item_with_sources(session: AsyncSession, item_id: int) -> NoticeItem | None:
    """按 id 查询事务，并加载来源消息。"""
    statement = (
        select(NoticeItem)
        .where(NoticeItem.id == item_id)
        .options(selectinload(NoticeItem.sources).selectinload(ItemSource.raw_message))
    )
    return await session.scalar(statement)


@wrap_dao_errors
async def get_latest_item_id(session: AsyncSession) -> int | None:
    """最新创建的事务 id，没有事务时为 None。"""
    return await session.scalar(select(NoticeItem.id).order_by(NoticeItem.id.desc()).limit(1))


@wrap_dao_errors
async def list_by_fingerprint(session: AsyncSession, fingerprint: str, created_after: int) -> list[NoticeItem]:
    """按文本指纹列出近期的事务，按创建先后排序。

    包括已忽略的（抑制重复推送），不包括已过期的：每周重复的同一句通知应当是新事务。
    """
    statement = (
        select(NoticeItem)
        .where(
            NoticeItem.fingerprint == fingerprint,
            NoticeItem.status != ItemStatus.EXPIRED,
            NoticeItem.gmt_create >= created_after,
        )
        .order_by(NoticeItem.id)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def get_first_source_sent_at(session: AsyncSession, item_id: int) -> int | None:
    """事务最早一条来源消息的发出时间；没有来源时为 None。"""
    statement = (
        select(func.min(RawMessage.sent_at))
        .join(ItemSource, ItemSource.raw_message_id == RawMessage.id)
        .where(ItemSource.item_id == item_id)
    )
    return await session.scalar(statement)


def _active_items_from_group_messages(group_id: int) -> Select[tuple[NoticeItem]]:
    return (
        select(NoticeItem)
        .join(ItemSource, ItemSource.item_id == NoticeItem.id)
        .join(RawMessage, RawMessage.id == ItemSource.raw_message_id)
        .where(NoticeItem.status.in_(ACTIVE_STATUSES), RawMessage.group_id == group_id)
        .order_by(NoticeItem.id.desc())
        .limit(1)
    )


@wrap_dao_errors
async def find_active_by_source_message(session: AsyncSession, group_id: int, message_id: str) -> NoticeItem | None:
    """来源里包含某条群消息的最新活跃事务。"""
    statement = _active_items_from_group_messages(group_id).where(RawMessage.message_id == message_id)
    return await session.scalar(statement)


@wrap_dao_errors
async def find_active_by_notice_sender(
    session: AsyncSession, group_id: int, sender_id: int, created_after: int
) -> NoticeItem | None:
    """某人在某群发的通知（直通消息）所生成的最新活跃事务。"""
    statement = _active_items_from_group_messages(group_id).where(
        RawMessage.sender_id == sender_id,
        RawMessage.is_announcement.is_(False),
        RawMessage.prefilter_result == PrefilterResult.DIRECT,
        NoticeItem.gmt_create >= created_after,
    )
    return await session.scalar(statement)


@wrap_dao_errors
async def list_merge_candidates(session: AsyncSession, created_after: int) -> list[NoticeItem]:
    """列出可能与新候选合并的活跃事务。"""
    statement = select(NoticeItem).where(NoticeItem.status.in_(ACTIVE_STATUSES), NoticeItem.gmt_create >= created_after)
    return list(await session.scalars(statement))


def _filtered(query: ItemQuery) -> Select[tuple[NoticeItem]]:
    statement = select(NoticeItem)
    if query.statuses:
        statement = statement.where(NoticeItem.status.in_(query.statuses))
    return statement


@wrap_dao_errors
async def list_page(session: AsyncSession, query: ItemQuery) -> tuple[list[NoticeItem], int]:
    """分页查询事务。

    Returns:
        (当前页事务, 符合条件的总数)。
    """
    base = _filtered(query)
    total = int(await session.scalar(select(func.count()).select_from(base.subquery())) or 0)
    statement = (
        base.order_by(*SORT_COLUMNS[query.sort], NoticeItem.id.desc())
        .offset((query.page - 1) * query.page_size)
        .limit(query.page_size)
    )
    return list(await session.scalars(statement)), total


@wrap_dao_errors
async def count_by_status(session: AsyncSession) -> dict[str, int]:
    """各状态事务数量。"""
    rows = await session.execute(select(NoticeItem.status, func.count()).group_by(NoticeItem.status))
    return {status: count for status, count in rows}


def _all_times_before(cutoff: int) -> ColumnElement[bool]:
    """活跃、带时间、且已有的开始与截止时间都早于 cutoff。"""
    has_time = or_(NoticeItem.start_at.is_not(None), NoticeItem.deadline_at.is_not(None))
    return and_(
        NoticeItem.status.in_(ACTIVE_STATUSES),
        has_time,
        or_(NoticeItem.start_at.is_(None), NoticeItem.start_at < cutoff),
        or_(NoticeItem.deadline_at.is_(None), NoticeItem.deadline_at < cutoff),
    )


@wrap_dao_errors
async def expire_due(session: AsyncSession, now: int) -> int:
    """把时间已全部过去的活跃事务标记为已过期（调用方负责提交）。

    用一条带条件的 UPDATE 完成判断与写入：写入时才看状态，不会把刚被人工忽略或确认的事务覆盖回去。

    Returns:
        标记为已过期的事务数。
    """
    statement = (
        update(NoticeItem)
        .where(_all_times_before(now))
        .values(status=ItemStatus.EXPIRED, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return result.rowcount


def _has_feedback() -> ColumnElement[bool]:
    return exists().where(Feedback.item_id == NoticeItem.id)


@wrap_dao_errors
async def mark_relevance(session: AsyncSession, item_id: int, *, is_relevant: bool, now: int) -> bool:
    """按人工判断更新事务状态（调用方负责提交）。

    相关：已过期的保持已过期（只记相关性），其余变为已确认；无关：变为已忽略。
    状态与相关性已经是目标值、且已经有过反馈时不更新。判断与写入在同一条 UPDATE 里完成，
    并发提交时以最后写入的为准。

    Returns:
        是否更新了；False 表示事务不存在或状态没有变化。
    """
    if is_relevant:
        new_status = case(
            (NoticeItem.status == ItemStatus.EXPIRED, literal(ItemStatus.EXPIRED.value)),
            else_=literal(ItemStatus.CONFIRMED.value),
        )
        is_target_status = NoticeItem.status.in_((ItemStatus.CONFIRMED, ItemStatus.EXPIRED))
    else:
        new_status = literal(ItemStatus.IGNORED.value)
        is_target_status = NoticeItem.status == ItemStatus.IGNORED
    is_unchanged = and_(is_target_status, NoticeItem.is_relevant.is_(is_relevant), _has_feedback())
    statement = (
        update(NoticeItem)
        .where(NoticeItem.id == item_id, ~is_unchanged)
        .values(status=new_status, is_relevant=is_relevant, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return result.rowcount > 0


@wrap_dao_errors
async def apply_correction(
    session: AsyncSession,
    item_id: int,
    *,
    title: str,
    start_at: int | None,
    deadline_at: int | None,
    location: str | None,
    action_required: str | None,
    now: int,
) -> bool:
    """写入人工纠正后的字段并标记为已确认、相关（调用方负责提交）。

    一条 UPDATE 写全部字段，并发纠正时以最后写入的为准。

    Returns:
        是否更新了；False 表示事务不存在。
    """
    statement = (
        update(NoticeItem)
        .where(NoticeItem.id == item_id)
        .values(
            status=ItemStatus.CONFIRMED,
            is_relevant=True,
            title=title,
            start_at=start_at,
            deadline_at=deadline_at,
            location=location,
            action_required=action_required,
            gmt_modified=now,
        )
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return result.rowcount > 0


@wrap_dao_errors
async def list_due_soon(session: AsyncSession, now: int, until: int) -> list[NoticeItem]:
    """列出开始或截止时间落在 [now, until) 内的活跃相关事务。"""
    in_window_start = NoticeItem.start_at.between(now, until - 1)
    in_window_deadline = NoticeItem.deadline_at.between(now, until - 1)
    statement = select(NoticeItem).where(
        NoticeItem.status.in_(ACTIVE_STATUSES),
        NoticeItem.is_relevant.is_(True),
        or_(in_window_start, in_window_deadline),
    )
    return list(await session.scalars(statement))


def _created_between_where(start: int, end: int, urgencies: Sequence[str]) -> list[ColumnElement[bool]]:
    return [
        NoticeItem.status.in_(ACTIVE_STATUSES),
        NoticeItem.urgency.in_(urgencies),
        NoticeItem.gmt_create.between(start, end - 1),
    ]


@wrap_dao_errors
async def list_latest_created_between(
    session: AsyncSession, start: int, end: int, urgencies: Sequence[str], limit: int
) -> list[NoticeItem]:
    """某时间段内创建、指定紧急度的活跃事务中最新的 ``limit`` 条，按创建时间升序返回（每日摘要用）。"""
    statement = (
        select(NoticeItem)
        .where(*_created_between_where(start, end, urgencies))
        .order_by(NoticeItem.gmt_create.desc(), NoticeItem.id.desc())
        .limit(limit)
    )
    return list(reversed(list(await session.scalars(statement))))


@wrap_dao_errors
async def count_created_between(session: AsyncSession, start: int, end: int, urgencies: Sequence[str]) -> int:
    """某时间段内创建、指定紧急度的活跃事务总数（每日摘要用）。"""
    statement = select(func.count()).select_from(NoticeItem).where(*_created_between_where(start, end, urgencies))
    return int(await session.scalar(statement) or 0)


@wrap_dao_errors
async def list_calendar_items(session: AsyncSession, min_confidence: float) -> list[NoticeItem]:
    """列出可进日历的事务，条件见 ``calendar_export_condition``。"""
    statement = select(NoticeItem).where(calendar_export_condition(min_confidence))
    return list(await session.scalars(statement))


def calendar_export_condition(min_confidence: float) -> ColumnElement[bool]:
    """可进 ICS 日历的条件：已确认，或待确认且相关、置信度达标；必须带时间。

    ICS 导出与详情页「日历」卡片共用这一个条件，两边的口径不会分叉。
    """
    has_time = or_(NoticeItem.start_at.is_not(None), NoticeItem.deadline_at.is_not(None))
    trusted_pending = (
        (NoticeItem.status == ItemStatus.PENDING)
        & NoticeItem.is_relevant.is_(True)
        & (NoticeItem.confidence >= min_confidence)
    )
    return and_(has_time, or_(NoticeItem.status == ItemStatus.CONFIRMED, trusted_pending))


@wrap_dao_errors
async def is_calendar_item(session: AsyncSession, item_id: int, min_confidence: float) -> bool:
    """某条事务是否会出现在 ICS 日历里（与 ``list_calendar_items`` 同一条件）。"""
    statement = select(NoticeItem.id).where(NoticeItem.id == item_id, calendar_export_condition(min_confidence))
    return await session.scalar(statement) is not None


def _active_where(statuses: Sequence[str], urgency: str | None) -> list[ColumnElement[bool]]:
    conditions = [NoticeItem.status.in_(statuses)]
    if urgency is not None:
        conditions.append(NoticeItem.urgency == urgency)
    return conditions


def _earliest_time() -> ColumnElement[int]:
    """开始与截止里较早的那个（只有一个时取那一个，都没有为 NULL）。SQLite 的两参 min 遇 NULL 得 NULL，先各自补齐。"""
    return func.min(
        func.coalesce(NoticeItem.start_at, NoticeItem.deadline_at),
        func.coalesce(NoticeItem.deadline_at, NoticeItem.start_at),
    )


@wrap_dao_errors
async def list_active(
    session: AsyncSession,
    limit: int,
    *,
    statuses: Sequence[str] = ACTIVE_STATUSES,
    urgency: str | None = None,
) -> list[NoticeItem]:
    """列出活跃事务，按时间紧迫度取前 ``limit`` 条：时间早的在前，没有时间的最后，同序时新的在前。

    Args:
        statuses: 只看这些状态，缺省为活跃（待确认、已确认）。
        urgency: 只看某个紧急度；None 表示不限。
    """
    earliest = _earliest_time()
    statement = (
        select(NoticeItem)
        .where(*_active_where(statuses, urgency))
        .order_by(earliest.is_(None), earliest, NoticeItem.id.desc())
        .limit(limit)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def count_active(
    session: AsyncSession, *, statuses: Sequence[str] = ACTIVE_STATUSES, urgency: str | None = None
) -> int:
    """活跃事务总数，条件同 ``list_active``（不受条数上限影响）。"""
    statement = select(func.count()).select_from(NoticeItem).where(*_active_where(statuses, urgency))
    return int(await session.scalar(statement) or 0)


@wrap_dao_errors
async def count_due_by(session: AsyncSession, now: int, until: int) -> int:
    """锚点不晚于 ``until`` 的活跃事务数：还有时间落在 [now, until) 内，或时间已全部过去。

    与看板「今天」页里归入「已逾期」「今天」两个分组的活跃事务同口径（``until`` 取明天零点）。
    """
    is_upcoming_soon = or_(
        NoticeItem.start_at.between(now, until - 1),
        NoticeItem.deadline_at.between(now, until - 1),
    )
    statement = (
        select(func.count())
        .select_from(NoticeItem)
        .where(or_(is_upcoming_soon, _all_times_before(now)), NoticeItem.status.in_(ACTIVE_STATUSES))
    )
    return int(await session.scalar(statement) or 0)


def _expired_unhandled_where(time_after: int, urgency: str | None) -> list[ColumnElement[bool]]:
    conditions = [
        NoticeItem.status == ItemStatus.EXPIRED,
        or_(NoticeItem.start_at >= time_after, NoticeItem.deadline_at >= time_after),
        ~_has_feedback(),
    ]
    if urgency is not None:
        conditions.append(NoticeItem.urgency == urgency)
    return conditions


@wrap_dao_errors
async def list_recent_expired_unhandled(
    session: AsyncSession, time_after: int, limit: int, *, urgency: str | None = None
) -> list[NoticeItem]:
    """列出自动过期、且从未收到过人工反馈的事务：开始或截止时间不早于 ``time_after``。

    这些是「时间到了但你一直没处理」的事务，看板把它们显示为已逾期。

    Args:
        urgency: 只看某个紧急度；None 表示不限。
    """
    statement = (
        select(NoticeItem)
        .where(*_expired_unhandled_where(time_after, urgency))
        .order_by(NoticeItem.id.desc())
        .limit(limit)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def count_recent_expired_unhandled(session: AsyncSession, time_after: int, *, urgency: str | None = None) -> int:
    """``list_recent_expired_unhandled`` 同口径的总数（不受条数上限影响）。"""
    statement = select(func.count()).select_from(NoticeItem).where(*_expired_unhandled_where(time_after, urgency))
    return int(await session.scalar(statement) or 0)


@wrap_dao_errors
async def search_page(session: AsyncSession, keyword: str, page: int, page_size: int) -> tuple[list[NoticeItem], int]:
    """按标题或摘要包含关键词分页搜索，新的在前。

    关键词作为绑定参数传入，其中的 ``%`` ``_`` 由 SQLAlchemy 转义，只按字面匹配。

    Returns:
        (当前页事务, 符合条件的总数)。
    """
    matched = or_(
        NoticeItem.title.contains(keyword, autoescape=True),
        NoticeItem.summary.contains(keyword, autoescape=True),
    )
    base = select(NoticeItem).where(matched)
    total = int(await session.scalar(select(func.count()).select_from(base.subquery())) or 0)
    statement = base.order_by(NoticeItem.id.desc()).offset((page - 1) * page_size).limit(page_size)
    return list(await session.scalars(statement)), total


@wrap_dao_errors
async def list_timed_between(
    session: AsyncSession, range_start: int, range_end: int, statuses: Sequence[str], limit: int
) -> list[NoticeItem]:
    """列出开始、截止或改期前的原定时间落在 [range_start, range_end) 内的事务（日历页用）。"""
    last = range_end - 1
    in_range = or_(
        NoticeItem.start_at.between(range_start, last),
        NoticeItem.deadline_at.between(range_start, last),
        NoticeItem.previous_start_at.between(range_start, last),
        NoticeItem.previous_deadline_at.between(range_start, last),
    )
    statement = select(NoticeItem).where(NoticeItem.status.in_(statuses), in_range).order_by(NoticeItem.id).limit(limit)
    return list(await session.scalars(statement))


@wrap_dao_errors
async def count_by_group(session: AsyncSession) -> dict[int, int]:
    """每个群整理出的事务数（按事务的首个来源群计）。"""
    rows = await session.execute(select(NoticeItem.group_id, func.count()).group_by(NoticeItem.group_id))
    return {group_id: count for group_id, count in rows}


@dataclass(frozen=True, slots=True)
class ItemState:
    """事务的状态快照：批量操作记录操作前后的状态，撤销时比对。"""

    item_id: int
    status: str
    is_relevant: bool
    gmt_modified: int


@wrap_dao_errors
async def list_states(session: AsyncSession, item_ids: Sequence[int]) -> dict[int, ItemState]:
    """按 id 读取事务的状态快照；不存在的 id 不在结果里。直接读库，不取会话里可能过期的对象。"""
    if not item_ids:
        return {}
    statement = select(NoticeItem.id, NoticeItem.status, NoticeItem.is_relevant, NoticeItem.gmt_modified).where(
        NoticeItem.id.in_(item_ids)
    )
    rows = await session.execute(statement)
    return {row.id: ItemState(row.id, row.status, row.is_relevant, row.gmt_modified) for row in rows}


@wrap_dao_errors
async def list_fresh_items(session: AsyncSession, item_ids: Sequence[int]) -> list[NoticeItem]:
    """按 id 读取事务，覆盖会话里已有的旧对象（刚用带条件的 UPDATE 改过状态时用）。"""
    if not item_ids:
        return []
    statement = (
        select(NoticeItem)
        .where(NoticeItem.id.in_(item_ids))
        .order_by(NoticeItem.id)
        .execution_options(populate_existing=True)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_active_ids(
    session: AsyncSession, limit: int, *, statuses: Sequence[str], urgency: str | None = None
) -> list[int]:
    """``list_active`` 同条件、同顺序的事务 id（批量操作按筛选条件重新计算集合时用）。"""
    earliest = _earliest_time()
    statement = (
        select(NoticeItem.id)
        .where(*_active_where(statuses, urgency))
        .order_by(earliest.is_(None), earliest, NoticeItem.id.desc())
        .limit(limit)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_recent_expired_unhandled_ids(
    session: AsyncSession, time_after: int, limit: int, *, urgency: str | None = None
) -> list[int]:
    """``list_recent_expired_unhandled`` 同条件、同顺序的事务 id。"""
    statement = (
        select(NoticeItem.id)
        .where(*_expired_unhandled_where(time_after, urgency))
        .order_by(NoticeItem.id.desc())
        .limit(limit)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_filtered_ids(session: AsyncSession, query: ItemQuery, limit: int) -> tuple[list[int], int]:
    """``list_page`` 同条件、同顺序的事务 id，从第一条起最多 ``limit`` 条（不分页）。

    Returns:
        (事务 id, 符合条件的总数)。
    """
    base = _filtered(query)
    total = int(await session.scalar(select(func.count()).select_from(base.subquery())) or 0)
    statement = (
        base.with_only_columns(NoticeItem.id).order_by(*SORT_COLUMNS[query.sort], NoticeItem.id.desc()).limit(limit)
    )
    return list(await session.scalars(statement)), total


@wrap_dao_errors
async def restore_if_unchanged(session: AsyncSession, applied: ItemState, previous: ItemState, now: int) -> bool:
    """事务的状态、相关性与修改时间仍是 ``applied`` 那一组时，改回 ``previous`` 的状态与相关性（调用方负责提交）。

    判断与写入在同一条 UPDATE 里：之后被人工改过、被过期扫描改过或并进了新消息的事务，修改时间已经变了，不会被覆盖。

    Returns:
        是否恢复了。
    """
    statement = (
        update(NoticeItem)
        .where(
            NoticeItem.id == applied.item_id,
            NoticeItem.status == applied.status,
            NoticeItem.is_relevant.is_(applied.is_relevant),
            NoticeItem.gmt_modified == applied.gmt_modified,
        )
        .values(status=previous.status, is_relevant=previous.is_relevant, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return result.rowcount > 0
