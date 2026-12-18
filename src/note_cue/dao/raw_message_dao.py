"""raw_message 表数据访问。"""

from collections.abc import Sequence
from typing import Any

from sqlalchemy import Integer, cast, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.message_consts import PENDING_RESULTS
from note_cue.consts.time_consts import MILLIS_PER_DAY
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import RawMessage


@wrap_dao_errors
async def insert_ignore_duplicate(session: AsyncSession, values: dict[str, Any]) -> int | None:
    """插入一条消息；(group_id, message_id) 已存在时忽略。

    Returns:
        新行 id；重复消息返回 None。
    """
    statement = (
        insert(RawMessage)
        .values(**values)
        .on_conflict_do_nothing(index_elements=[RawMessage.group_id, RawMessage.message_id])
        .returning(RawMessage.id)
    )
    return (await session.execute(statement)).scalar_one_or_none()


@wrap_dao_errors
async def get_by_message_id(session: AsyncSession, group_id: int, message_id: str) -> RawMessage | None:
    """按群号与消息 id 查询。"""
    statement = select(RawMessage).where(RawMessage.group_id == group_id, RawMessage.message_id == message_id)
    return await session.scalar(statement)


@wrap_dao_errors
async def get_latest_from_sender(
    session: AsyncSession, group_id: int, sender_id: int, sent_at_or_before: int
) -> RawMessage | None:
    """同群同发送者在给定时刻（含）之前的最近一条非公告消息。"""
    statement = (
        select(RawMessage)
        .where(
            RawMessage.group_id == group_id,
            RawMessage.sender_id == sender_id,
            RawMessage.is_announcement.is_(False),
            RawMessage.sent_at <= sent_at_or_before,
        )
        .order_by(RawMessage.sent_at.desc(), RawMessage.id.desc())
        .limit(1)
    )
    return await session.scalar(statement)


@wrap_dao_errors
async def list_recent_from_sender(
    session: AsyncSession, group_id: int, sender_id: int, before_message_id: str, sent_at_or_before: int, limit: int
) -> list[RawMessage]:
    """同群同发送者在某条消息之前（发送时间不晚于它，不含它自身）的最近几条非公告消息，按发送时间降序。"""
    statement = (
        select(RawMessage)
        .where(
            RawMessage.group_id == group_id,
            RawMessage.sender_id == sender_id,
            RawMessage.is_announcement.is_(False),
            RawMessage.message_id != before_message_id,
            RawMessage.sent_at <= sent_at_or_before,
        )
        .order_by(RawMessage.sent_at.desc(), RawMessage.id.desc())
        .limit(limit)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_group_messages_between(
    session: AsyncSession, group_id: int, sent_from: int, sent_to: int, limit: int
) -> list[RawMessage]:
    """某群在时间段内（含两端）的非公告消息，不论预筛结果，按发送时间升序。"""
    statement = (
        select(RawMessage)
        .where(
            RawMessage.group_id == group_id,
            RawMessage.is_announcement.is_(False),
            RawMessage.sent_at >= sent_from,
            RawMessage.sent_at <= sent_to,
        )
        .order_by(RawMessage.sent_at, RawMessage.id)
        .limit(limit)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_pending(session: AsyncSession, sent_before: int, limit: int) -> list[RawMessage]:
    """列出未处理且需要判断的消息，按发送时间升序；模型请求失败后还在退避期的消息不列出。

    Args:
        sent_before: 只取不晚于该时间的消息；同时作为「现在」判断退避期是否已过。
        limit: 最多返回条数。
    """
    statement = (
        select(RawMessage)
        .where(
            RawMessage.is_processed.is_(False),
            RawMessage.prefilter_result.in_(PENDING_RESULTS),
            RawMessage.sent_at <= sent_before,
            or_(RawMessage.retry_after.is_(None), RawMessage.retry_after <= sent_before),
        )
        .order_by(RawMessage.sent_at, RawMessage.id)
        .limit(limit)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def mark_processed(session: AsyncSession, ids: Sequence[int], now: int) -> None:
    """把消息标记为已处理。"""
    if not ids:
        return
    statement = update(RawMessage).where(RawMessage.id.in_(ids)).values(is_processed=True, gmt_modified=now)
    await session.execute(statement)


@wrap_dao_errors
async def defer_after_llm_failure(
    session: AsyncSession, ids: Sequence[int], failures: int, retry_after: int, now: int
) -> None:
    """模型请求失败：记下失败轮数，到 ``retry_after`` 之前不再处理这些消息（调用方负责提交）。"""
    if not ids:
        return
    statement = (
        update(RawMessage)
        .where(RawMessage.id.in_(ids))
        .values(llm_request_failures=failures, retry_after=retry_after, gmt_modified=now)
    )
    await session.execute(statement)


@wrap_dao_errors
async def count_messages(session: AsyncSession) -> int:
    """消息总数。"""
    return int(await session.scalar(select(func.count()).select_from(RawMessage)) or 0)


@wrap_dao_errors
async def count_daily_by_group(session: AsyncSession, since: int) -> dict[int, dict[int, int]]:
    """``since`` 之后每个群每天收到的消息数。

    Args:
        since: 起点，通常是某天的本地零点；第 0 天即从它开始的 24 小时。

    Returns:
        群号 → {第几天: 消息数}，没有消息的日子不在内。
    """
    day_index = cast((RawMessage.sent_at - since) / MILLIS_PER_DAY, Integer)
    statement = (
        select(RawMessage.group_id, day_index, func.count())
        .where(RawMessage.sent_at >= since)
        .group_by(RawMessage.group_id, day_index)
    )
    counts: dict[int, dict[int, int]] = {}
    for group_id, day, count in await session.execute(statement):
        counts.setdefault(group_id, {})[int(day)] = int(count)
    return counts


@wrap_dao_errors
async def list_existing_message_ids(session: AsyncSession, group_id: int, message_ids: Sequence[str]) -> set[str]:
    """给定的消息 id 里，已在库中的那些。"""
    if not message_ids:
        return set()
    statement = select(RawMessage.message_id).where(
        RawMessage.group_id == group_id, RawMessage.message_id.in_(list(message_ids))
    )
    return set(await session.scalars(statement))
