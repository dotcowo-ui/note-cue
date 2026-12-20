"""看板「维护」的数据访问：maintenance_job / maintenance_queue 表，及重新整理、整理现有事务要用的批量查询与删除。"""

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import ColumnElement, delete, exists, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.item_consts import ACTIVE_STATUSES, ItemStatus
from note_cue.consts.maintenance_consts import MaintenanceKind, MaintenanceStatus
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import (
    Feedback,
    ItemSource,
    LlmUsage,
    MaintenanceJob,
    MaintenanceQueue,
    NoticeItem,
    RawMessage,
)

HUMAN_HANDLED_STATUSES = (ItemStatus.CONFIRMED, ItemStatus.IGNORED)
"""只有人工操作才会进入的状态：确认（含纠正）与忽略。过期由定时任务自动设置，不算人工处理。"""
ID_CHUNK_SIZE = 500
"""按 id 批量查询 / 删除时每条语句的 id 数，避免超出 SQLite 的参数个数上限。"""
UNFINISHED_STATUSES = (MaintenanceStatus.RUNNING, MaintenanceStatus.PAUSED)


@dataclass(frozen=True, slots=True)
class ItemSourceRow:
    """事务与一条来源消息的关联，带上消息的预筛结果（判断它是候选正文还是群内讨论）。"""

    item_id: int
    raw_message_id: int
    prefilter_result: str
    sent_at: int


@dataclass(frozen=True, slots=True)
class TidyItemRow:
    """整理现有事务时判重所需的字段。"""

    id: int
    group_id: int
    title: str
    start_at: int | None
    deadline_at: int | None
    gmt_create: int
    is_human_handled: bool


def _has_feedback() -> ColumnElement[bool]:
    return exists().where(Feedback.item_id == NoticeItem.id)


def _is_human_handled() -> ColumnElement[bool]:
    """有人工反馈记录，或处于只有人工操作才会进入的状态。"""
    return or_(NoticeItem.status.in_(HUMAN_HANDLED_STATUSES), _has_feedback())


@wrap_dao_errors
async def list_human_handled_item_ids(session: AsyncSession) -> set[int]:
    """人工处理过的事务 id。"""
    return set(await session.scalars(select(NoticeItem.id).where(_is_human_handled())))


@wrap_dao_errors
async def list_all_item_ids(session: AsyncSession) -> set[int]:
    """全部事务 id。"""
    return set(await session.scalars(select(NoticeItem.id)))


@wrap_dao_errors
async def list_item_sources(session: AsyncSession) -> list[ItemSourceRow]:
    """全部事务的来源消息关联（来源消息已被删除的，关联已随外键级联删除）。"""
    statement = select(
        ItemSource.item_id, ItemSource.raw_message_id, RawMessage.prefilter_result, RawMessage.sent_at
    ).join(RawMessage, RawMessage.id == ItemSource.raw_message_id)
    return [ItemSourceRow(*row) for row in await session.execute(statement)]


@wrap_dao_errors
async def list_messages_by_ids(session: AsyncSession, ids: Sequence[int]) -> list[RawMessage]:
    """按 id 取消息，按发送时间升序。"""
    if not ids:
        return []
    messages: list[RawMessage] = []
    for start in range(0, len(ids), ID_CHUNK_SIZE):
        chunk = list(ids[start : start + ID_CHUNK_SIZE])
        messages.extend(await session.scalars(select(RawMessage).where(RawMessage.id.in_(chunk))))
    return sorted(messages, key=lambda message: (message.sent_at, message.id))


@wrap_dao_errors
async def delete_items(session: AsyncSession, item_ids: Sequence[int]) -> int:
    """删除事务（来源关联、反馈随外键级联删除，推送记录的事务 id 置空）。调用方负责提交。

    Returns:
        删除的条数。
    """
    deleted = 0
    ids = list(item_ids)
    for start in range(0, len(ids), ID_CHUNK_SIZE):
        chunk = ids[start : start + ID_CHUNK_SIZE]
        result = await session.execute(
            delete(NoticeItem).where(NoticeItem.id.in_(chunk)).execution_options(synchronize_session=False)
        )
        deleted += result.rowcount
    return deleted


@wrap_dao_errors
async def insert_job(session: AsyncSession, job: MaintenanceJob) -> MaintenanceJob:
    """新增任务并刷新出 id（调用方负责提交）。"""
    session.add(job)
    await session.flush()
    return job


@wrap_dao_errors
async def get_job(session: AsyncSession, job_id: int) -> MaintenanceJob | None:
    """按 id 取任务。"""
    return await session.get(MaintenanceJob, job_id)


@wrap_dao_errors
async def get_unfinished_job(session: AsyncSession, kind: MaintenanceKind) -> MaintenanceJob | None:
    """进行中或暂停中的任务（同一类型最多一个），没有时为 None。"""
    statement = (
        select(MaintenanceJob)
        .where(MaintenanceJob.kind == kind, MaintenanceJob.status.in_(UNFINISHED_STATUSES))
        .order_by(MaintenanceJob.id.desc())
        .limit(1)
    )
    return await session.scalar(statement)


@wrap_dao_errors
async def list_recent_jobs(session: AsyncSession, limit: int) -> list[MaintenanceJob]:
    """最近的任务，新的在前。"""
    statement = select(MaintenanceJob).order_by(MaintenanceJob.id.desc()).limit(limit)
    return list(await session.scalars(statement))


@wrap_dao_errors
async def enqueue_messages(session: AsyncSession, job_id: int, messages: Sequence[tuple[int, int]]) -> None:
    """把 (消息 id, 发出时间) 排进任务队列（调用方负责提交）。"""
    if not messages:
        return
    rows = [{"job_id": job_id, "raw_message_id": raw_id, "sent_at": sent_at} for raw_id, sent_at in messages]
    for start in range(0, len(rows), ID_CHUNK_SIZE):
        await session.execute(insert(MaintenanceQueue), rows[start : start + ID_CHUNK_SIZE])


@wrap_dao_errors
async def list_queued_messages(session: AsyncSession, job_id: int, limit: int) -> list[RawMessage]:
    """队列里最早的一批消息，按发送时间升序。"""
    statement = (
        select(RawMessage)
        .join(MaintenanceQueue, MaintenanceQueue.raw_message_id == RawMessage.id)
        .where(MaintenanceQueue.job_id == job_id)
        .order_by(MaintenanceQueue.sent_at, MaintenanceQueue.raw_message_id)
        .limit(limit)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def count_queued(session: AsyncSession, job_id: int) -> int:
    """队列里剩下的消息数（原始消息被删掉的随外键级联移出队列）。"""
    statement = select(func.count()).select_from(MaintenanceQueue).where(MaintenanceQueue.job_id == job_id)
    return int(await session.scalar(statement) or 0)


@wrap_dao_errors
async def dequeue_messages(session: AsyncSession, job_id: int, raw_message_ids: Sequence[int]) -> int:
    """把判断完的消息移出队列（调用方负责提交）。

    Returns:
        实际移出的条数（同一条消息只算一次）。
    """
    if not raw_message_ids:
        return 0
    statement = delete(MaintenanceQueue).where(
        MaintenanceQueue.job_id == job_id, MaintenanceQueue.raw_message_id.in_(list(raw_message_ids))
    )
    return (await session.execute(statement)).rowcount


@wrap_dao_errors
async def add_job_counts(session: AsyncSession, job_id: int, now: int, **increments: int) -> None:
    """给任务的计数字段做原子累加（调用方负责提交）。

    Args:
        increments: 字段名 → 增量；字段名必须是 ``MaintenanceJob`` 的整数计数列，由调用方写定。
    """
    values = {name: getattr(MaintenanceJob, name) + amount for name, amount in increments.items()}
    statement = update(MaintenanceJob).where(MaintenanceJob.id == job_id).values(**values, gmt_modified=now)
    await session.execute(statement.execution_options(synchronize_session=False))


@wrap_dao_errors
async def set_job_status(
    session: AsyncSession, job_id: int, status: MaintenanceStatus, pause_reason: str, now: int
) -> None:
    """更新任务状态（调用方负责提交）；结束时记下结束时刻。"""
    finished_at = now if status == MaintenanceStatus.DONE else None
    statement = (
        update(MaintenanceJob)
        .where(MaintenanceJob.id == job_id)
        .values(status=status, pause_reason=pause_reason, finished_at=finished_at, gmt_modified=now)
    )
    await session.execute(statement.execution_options(synchronize_session=False))


@wrap_dao_errors
async def list_tidy_items(session: AsyncSession) -> list[TidyItemRow]:
    """活跃事务的判重字段，按 id 升序（早创建的在前）。"""
    statement = (
        select(
            NoticeItem.id,
            NoticeItem.group_id,
            NoticeItem.title,
            NoticeItem.start_at,
            NoticeItem.deadline_at,
            NoticeItem.gmt_create,
            _is_human_handled(),
        )
        .where(NoticeItem.status.in_(ACTIVE_STATUSES))
        .order_by(NoticeItem.id)
    )
    return [TidyItemRow(*row) for row in await session.execute(statement)]


@wrap_dao_errors
async def move_sources(session: AsyncSession, from_item_id: int, to_item_id: int, now: int) -> None:
    """把一个事务的来源消息关联挪到另一个事务上，已关联的跳过（调用方负责提交）。"""
    existing = select(ItemSource.raw_message_id).where(ItemSource.item_id == to_item_id)
    moving = select(ItemSource.raw_message_id).where(
        ItemSource.item_id == from_item_id, ItemSource.raw_message_id.not_in(existing)
    )
    for raw_message_id in list(await session.scalars(moving)):
        session.add(ItemSource(item_id=to_item_id, raw_message_id=raw_message_id, gmt_create=now))
    await session.flush()


@wrap_dao_errors
async def average_call_cost_micro_usd(session: AsyncSession) -> int | None:
    """历史上每次模型调用的平均估算费用（微美元，向下取整）；还没有调用记录时为 None。"""
    average = await session.scalar(select(func.avg(LlmUsage.cost_micro_usd)))
    return int(average) if average is not None else None
