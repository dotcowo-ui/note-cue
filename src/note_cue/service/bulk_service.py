"""事务列表的批量处理：勾选多条一次确认 / 忽略，限时撤销。

只复用单条反馈已有的状态流转（``item_dao.mark_relevance``）：确认相关 → 已确认（已过期的保持已过期），
忽略 → 已忽略。归档页的「恢复」就是确认相关，把已忽略的事务改回已确认；不新增「改回待确认」之类的语义。
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import now_millis
from note_cue.consts.bulk_consts import BULK_UNDO_WINDOW_SECONDS, BULK_VERDICTS, MAX_BULK_ITEMS, FeedbackSource
from note_cue.consts.item_consts import ACTIVE_STATUSES, FeedbackVerdict, ItemStatus, Urgency
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_SECOND
from note_cue.consts.web_consts import OVERDUE_LOOKBACK_DAYS, ItemSortField, ListScope
from note_cue.dao import bulk_dao, feedback_dao, item_dao
from note_cue.dao.database import SessionFactory
from note_cue.dao.item_dao import ItemQuery, ItemState
from note_cue.model.orm import BulkBatch, BulkBatchItem, Feedback
from note_cue.service.dashboard_service import ARCHIVED_STATUSES
from note_cue.service.errors import BulkLimitError, BulkUndoUnavailableError, InvalidInputError
from note_cue.service.feedback_service import expected_output

logger = logging.getLogger(__name__)

UNDO_WINDOW_MILLIS = BULK_UNDO_WINDOW_SECONDS * MILLIS_PER_SECOND
FIRST_PAGE = 1


@dataclass(frozen=True, slots=True)
class BulkCriteria:
    """「选择全部符合条件的」提交的筛选条件，与列表页的查询参数同口径（已由 Web 层校验）。"""

    scope: ListScope
    status: ItemStatus | None = None
    """只对「全部事务」有效。"""
    urgency: Urgency | None = None
    """只对「收件箱」有效。"""
    sort: ItemSortField = ItemSortField.CREATED
    """只对「全部事务」有效：超过单次上限时按这个顺序取前面的。"""


@dataclass(frozen=True, slots=True)
class BulkBatchSummary:
    """一次批量操作的结果，列表页顶部的提示用。"""

    batch_id: int
    verdict: FeedbackVerdict
    changed_count: int
    remaining_count: int
    is_undone: bool
    restored_count: int
    can_undo: bool
    """还能撤销：没撤销过、有实际改动、且没过撤销时限。"""


class BulkService:
    """批量处理服务。"""

    def __init__(self, session_factory: SessionFactory, tz: ZoneInfo) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            tz: 本地时区（反馈样例里的时间按它格式化）。
        """
        self._session_factory = session_factory
        self._tz = tz

    async def apply_to_ids(self, verdict: FeedbackVerdict, item_ids: Sequence[int]) -> BulkBatchSummary:
        """对逐条勾选的事务执行批量反馈；不存在的 id 跳过。

        Args:
            verdict: 确认相关或忽略。
            item_ids: 勾选的事务 id（已由 Web 层校验范围），重复的只算一次。

        Raises:
            InvalidInputError: verdict 不支持批量，或没有勾选任何事务。
            BulkLimitError: 勾选的事务超过 ``MAX_BULK_ITEMS``。
            DAOError: 数据库读写失败。
        """
        unique_ids = list(dict.fromkeys(item_ids))
        if not unique_ids:
            raise InvalidInputError("no item selected")
        if len(unique_ids) > MAX_BULK_ITEMS:
            raise BulkLimitError(f"too many items: {len(unique_ids)}")
        _check_verdict(verdict)
        now = now_millis()
        async with self._session_factory() as session:
            summary = await self._apply(session, verdict, unique_ids, 0, now)
            await session.commit()
        return summary

    async def apply_to_matching(self, verdict: FeedbackVerdict, criteria: BulkCriteria) -> BulkBatchSummary:
        """对全部符合筛选条件的事务执行批量反馈：集合在服务端按条件重新计算，不信任页面上的勾选。

        页面载入之后新进来、或已被别处处理掉的事务都以执行这一刻的库为准，避免过期页面误改。
        超过 ``MAX_BULK_ITEMS`` 时按页面同样的先后顺序只处理前面的，``remaining_count`` 报出还剩多少条。

        Raises:
            InvalidInputError: verdict 不支持批量。
            DAOError: 数据库读写失败。
        """
        _check_verdict(verdict)
        now = now_millis()
        async with self._session_factory() as session:
            item_ids, total = await self._matching_ids(session, criteria, now)
            summary = await self._apply(session, verdict, item_ids, max(0, total - len(item_ids)), now)
            await session.commit()
        return summary

    async def undo(self, batch_id: int) -> BulkBatchSummary:
        """撤销一次批量操作：只恢复之后没再被改过的事务，并删掉这次记下的反馈。

        Raises:
            BulkUndoUnavailableError: 批次不存在、已撤销过或已过撤销时限。
            DAOError: 数据库读写失败。
        """
        now = now_millis()
        async with self._session_factory() as session:
            if not await bulk_dao.claim_undo(session, batch_id, now - UNDO_WINDOW_MILLIS, now):
                raise BulkUndoUnavailableError(f"batch not undoable: {batch_id}")
            restored_feedback_ids: list[int] = []
            restored_count = 0
            for entry in await bulk_dao.list_entries(session, batch_id):
                applied = ItemState(
                    entry.item_id, entry.applied_status, entry.applied_is_relevant, entry.applied_modified
                )
                previous = ItemState(entry.item_id, entry.previous_status, entry.previous_is_relevant, now)
                if not await item_dao.restore_if_unchanged(session, applied, previous, now):
                    continue
                restored_count += 1
                if entry.feedback_id is not None:
                    restored_feedback_ids.append(entry.feedback_id)
            await feedback_dao.delete_by_ids(session, restored_feedback_ids)
            await bulk_dao.set_restored_count(session, batch_id, restored_count)
            await session.commit()
            batch = await bulk_dao.get_batch(session, batch_id)
            if batch is None:
                raise BulkUndoUnavailableError(f"batch vanished: {batch_id}")
            await session.refresh(batch)
            summary = _summarize(batch, now)
        logger.info("bulk undone, batch_id=%d, restored=%d", batch_id, restored_count)
        return summary

    async def batch_summary(self, batch_id: int) -> BulkBatchSummary | None:
        """某次批量操作的结果；批次不存在（或已清理）时返回 None。

        Raises:
            DAOError: 查询失败。
        """
        async with self._session_factory() as session:
            batch = await bulk_dao.get_batch(session, batch_id)
            return _summarize(batch, now_millis()) if batch is not None else None

    async def _matching_ids(self, session: AsyncSession, criteria: BulkCriteria, now: int) -> tuple[list[int], int]:
        """按列表页同样的条件算出事务 id（最多 ``MAX_BULK_ITEMS`` 条）与总数。"""
        scope = criteria.scope
        if scope in (ListScope.TODAY, ListScope.INBOX):
            # 与看板快照同口径：活跃事务（收件箱只看待确认）加上最近自动过期、从未处理过的；已逾期的排在前面
            statuses = ACTIVE_STATUSES if scope == ListScope.TODAY else (ItemStatus.PENDING,)
            urgency = criteria.urgency if scope == ListScope.INBOX else None
            overdue_after = now - OVERDUE_LOOKBACK_DAYS * MILLIS_PER_DAY
            overdue = await item_dao.list_recent_expired_unhandled_ids(
                session, overdue_after, MAX_BULK_ITEMS, urgency=urgency
            )
            active = await item_dao.list_active_ids(session, MAX_BULK_ITEMS, statuses=statuses, urgency=urgency)
            total = await item_dao.count_active(session, statuses=statuses, urgency=urgency)
            total += await item_dao.count_recent_expired_unhandled(session, overdue_after, urgency=urgency)
            return [*overdue, *active][:MAX_BULK_ITEMS], total
        if scope == ListScope.ARCHIVE:
            query = ItemQuery(ARCHIVED_STATUSES, ItemSortField.CREATED, FIRST_PAGE, MAX_BULK_ITEMS)
        else:
            statuses = (criteria.status,) if criteria.status is not None else ()
            query = ItemQuery(statuses, criteria.sort, FIRST_PAGE, MAX_BULK_ITEMS)
        return await item_dao.list_filtered_ids(session, query, MAX_BULK_ITEMS)

    async def _apply(
        self, session: AsyncSession, verdict: FeedbackVerdict, item_ids: list[int], remaining: int, now: int
    ) -> BulkBatchSummary:
        """在调用方的事务里逐条改状态（与单条反馈同一条带条件的 UPDATE）、记反馈与撤销明细。"""
        is_relevant = verdict == FeedbackVerdict.RELEVANT
        before = await item_dao.list_states(session, item_ids)
        changed_ids: list[int] = []
        for item_id in item_ids:
            if item_id in before and await item_dao.mark_relevance(session, item_id, is_relevant=is_relevant, now=now):
                changed_ids.append(item_id)
        items = await item_dao.list_fresh_items(session, changed_ids)
        feedbacks = [
            Feedback(
                item_id=item.id,
                verdict=verdict,
                source_text=item.source_text,
                expected=expected_output(item, self._tz),
                source=FeedbackSource.BULK,
                gmt_create=now,
            )
            for item in items
        ]
        await feedback_dao.insert_feedbacks(session, feedbacks)
        entries = [
            BulkBatchItem(
                item_id=item.id,
                previous_status=before[item.id].status,
                previous_is_relevant=before[item.id].is_relevant,
                applied_status=item.status,
                applied_is_relevant=item.is_relevant,
                applied_modified=item.gmt_modified,
                feedback_id=feedback.id,
            )
            for item, feedback in zip(items, feedbacks, strict=True)
        ]
        # 顺手清掉已过撤销时限的旧批次，表不会无限增长
        await bulk_dao.delete_created_before(session, now - UNDO_WINDOW_MILLIS)
        batch = BulkBatch(
            verdict=verdict,
            changed_count=len(entries),
            remaining_count=remaining,
            restored_count=0,
            gmt_create=now,
            gmt_modified=now,
        )
        batch = await bulk_dao.insert_batch(session, batch, entries)
        logger.info(
            "bulk applied, verdict=%s, requested=%d, changed=%d, remaining=%d, batch_id=%d",
            verdict,
            len(item_ids),
            len(entries),
            remaining,
            batch.id,
        )
        return _summarize(batch, now)


def _check_verdict(verdict: FeedbackVerdict) -> None:
    if verdict not in BULK_VERDICTS:
        raise InvalidInputError(f"verdict not supported in bulk: {verdict}")


def _summarize(batch: BulkBatch, now: int) -> BulkBatchSummary:
    is_undone = batch.undone_at is not None
    is_within_window = now - batch.gmt_create < UNDO_WINDOW_MILLIS
    return BulkBatchSummary(
        batch_id=batch.id,
        verdict=FeedbackVerdict(batch.verdict),
        changed_count=batch.changed_count,
        remaining_count=batch.remaining_count,
        is_undone=is_undone,
        restored_count=batch.restored_count,
        can_undo=not is_undone and batch.changed_count > 0 and is_within_window,
    )
