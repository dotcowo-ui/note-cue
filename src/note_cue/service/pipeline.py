"""处理流水线：待处理消息 → 聚合 → 模型判断 → 事务整理 → 即时推送。

补拉进来的历史消息（见 ``history_policy``）照常判断、生成事务，但不排即时推送。
"""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import asdict, dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import now_millis
from note_cue.consts.item_consts import UpsertChange
from note_cue.consts.llm_consts import LLM_REQUEST_RETRY_DELAYS_SECONDS, MAX_LLM_REQUEST_ROUNDS
from note_cue.consts.message_consts import MAX_CONVERSATION_MILLIS
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.dao import group_dao, raw_message_dao
from note_cue.dao.database import SessionFactory
from note_cue.dao.errors import DAOError
from note_cue.model.orm import NoticeItem, RawMessage
from note_cue.model.schemas import Candidate, RelatedItem
from note_cue.service.aggregate_service import aggregate, collect_conversation
from note_cue.service.classify_service import ClassifyService
from note_cue.service.correction_service import find_correction_target
from note_cue.service.history_policy import is_history_candidate, is_history_message
from note_cue.service.item_service import ItemChangeHook, ItemService
from note_cue.service.notify_service import NotifyService

logger = logging.getLogger(__name__)

PIPELINE_BATCH_SIZE = 200
CONVERSATION_MESSAGE_LIMIT = 500


@dataclass(slots=True)
class PipelineStats:
    """一轮处理的统计。"""

    messages: int = 0
    candidates: int = 0
    created: int = 0
    merged: int = 0
    rescheduled: int = 0
    skipped: int = 0
    deferred: int = 0
    """模型请求失败、留到后面几轮重试的候选数。"""
    notified: int = 0
    silenced: int = 0
    """全是历史消息、写入事务但不即时推送的候选数。"""


class Pipeline:
    """处理流水线。同一时刻只运行一轮。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        classify: ClassifyService,
        items: ItemService,
        notify: NotifyService,
        window_millis: int,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            classify / items / notify: 各环节服务。
            window_millis: 聚合窗口；消息至少静置这么久才处理，以便合并连续消息。
        """
        self._session_factory = session_factory
        self._classify = classify
        self._items = items
        self._notify = notify
        self._window_millis = window_millis
        self._lock = asyncio.Lock()

    @property
    def lock(self) -> asyncio.Lock:
        """流水线锁：维护任务改动事务库时持有它，避免与同一时刻的一轮处理交错写入。"""
        return self._lock

    async def run_once(self) -> PipelineStats:
        """处理一批待处理消息。

        Raises:
            DAOError: 数据库读写失败（已处理的候选不会回滚）。
        """
        async with self._lock:
            return await self._run()

    async def _run(self) -> PipelineStats:
        stats = PipelineStats()
        now = now_millis()
        async with self._session_factory() as session:
            messages = await raw_message_dao.list_pending(session, now, PIPELINE_BATCH_SIZE)
        if not messages:
            return stats
        candidates = await self.prepare_candidates(messages, now, wait_for_quiet=True)
        if not candidates:
            return stats
        stats.messages = sum(len(candidate.raw_message_ids) for candidate in candidates)
        stats.candidates = len(candidates)
        failures = {message.id: message.llm_request_failures for message in messages}
        fresh_ids = {message.id for message in messages if not is_history_message(message)}
        for candidate in candidates:
            outcome = await self._classify.classify(candidate)
            failed_rounds = max(failures.get(raw_id, 0) for raw_id in candidate.raw_message_ids) + 1
            if outcome.is_transient and failed_rounds < MAX_LLM_REQUEST_ROUNDS:
                await self._defer(candidate, failed_rounds)
                stats.deferred += 1
                continue
            is_silent = is_history_candidate(candidate.raw_message_ids, fresh_ids)
            result = await self._items.upsert(candidate, outcome, self._before_commit(candidate, is_silent=is_silent))
            self._count(stats, result.change)
            if is_silent:
                stats.silenced += 1
                continue
            if result.item_id is not None:
                stats.notified += await self._deliver(result.item_id)
        logger.info("pipeline round, %s", asdict(stats))
        return stats

    async def prepare_candidates(
        self, messages: Sequence[RawMessage], now: int, *, wait_for_quiet: bool
    ) -> list[Candidate]:
        """把消息聚合为候选，并附上群内讨论与可能相关的已有事务。

        Args:
            messages: 要判断的消息，按发送时间升序。
            now: 当前时刻。
            wait_for_quiet: 是否只取讨论已经安静下来的候选（实时处理需要；重新整理的旧消息不需要等）。

        Raises:
            DAOError: 数据库读取失败。
        """
        async with self._session_factory() as session:
            groups = await group_dao.list_groups(session)
            reply_texts = await self._load_reply_texts(session, messages)
        notes = {group.group_id: group.note for group in groups}
        candidates = aggregate(messages, self._window_millis, notes, reply_texts)
        return await self._ready_candidates(candidates, now, wait_for_quiet=wait_for_quiet)

    def _before_commit(self, candidate: Candidate, *, is_silent: bool) -> ItemChangeHook:
        """与事务写入同时提交：标记消息已处理、排队要发的推送（outbox），三者要么都成功要么都不成功。

        Args:
            is_silent: 历史候选：只标记已处理，不排推送。
        """

        async def hook(session: AsyncSession, item: NoticeItem | None, change: UpsertChange) -> None:
            await raw_message_dao.mark_processed(session, candidate.raw_message_ids, now_millis())
            if not is_silent:
                await self._notify.enqueue_item_change(session, item, change)

        return hook

    async def _defer(self, candidate: Candidate, failed_rounds: int) -> None:
        """模型请求失败：先不降级，记下失败轮数，退避一段时间后再判断，期间不占流水线。"""
        now = now_millis()
        retry_after = now + LLM_REQUEST_RETRY_DELAYS_SECONDS[failed_rounds - 1] * MILLIS_PER_SECOND
        async with self._session_factory() as session:
            await raw_message_dao.defer_after_llm_failure(
                session, candidate.raw_message_ids, failed_rounds, retry_after, now
            )
            await session.commit()
        logger.warning("llm request failed, candidate deferred, round=%d/%d", failed_rounds, MAX_LLM_REQUEST_ROUNDS)

    async def _deliver(self, item_id: int) -> int:
        """发送随事务排队的推送；数据库出错时留在队列里由补发任务处理，不影响同一轮后面的候选。"""
        try:
            return await self._notify.deliver_queued(item_id)
        except DAOError as e:
            logger.error("queued notify delivery failed, item_id=%s, error_type=%s", item_id, type(e).__name__)
            return 0

    async def _ready_candidates(
        self, candidates: list[Candidate], now: int, *, wait_for_quiet: bool = True
    ) -> list[Candidate]:
        """筛出讨论已结束的候选并附上群内讨论。

        讨论窗口滑动计时：每来一条和通知有关的发言（发起人发言、回复、@发起人）就重新计时，安静满一个窗口才处理，
        避免讨论还没完就把通知发出去；
        从首条消息起超过 ``MAX_CONVERSATION_MILLIS`` 仍有人在说，也照常处理。
        ``wait_for_quiet`` 为 False 时不筛，全部候选都附上讨论后返回。
        """
        cutoff = now - self._window_millis
        ready: list[Candidate] = []
        async with self._session_factory() as session:
            for candidate in candidates:
                has_waited_too_long = not wait_for_quiet or now - candidate.first_sent_at >= MAX_CONVERSATION_MILLIS
                if candidate.last_sent_at > cutoff and not has_waited_too_long:
                    # 候选自己的最后一条消息都还在窗口内，对话不可能已经安静，省掉这次查询
                    continue
                group_messages = await raw_message_dao.list_group_messages_between(
                    session,
                    candidate.group_id,
                    candidate.first_sent_at,
                    candidate.first_sent_at + MAX_CONVERSATION_MILLIS,
                    CONVERSATION_MESSAGE_LIMIT,
                )
                conversation = collect_conversation(candidate, group_messages, self._window_millis)
                is_quiet = conversation.end_at <= cutoff
                if not (is_quiet or has_waited_too_long):
                    continue
                candidate.discussion = conversation.discussion
                candidate.related_item = await self._related_item(session, candidate, now)
                ready.append(candidate)
        return ready

    @staticmethod
    async def _related_item(session: AsyncSession, candidate: Candidate, now: int) -> RelatedItem | None:
        """候选可能在修改的已有事务：交给模型时带上它，模型判定是修改的话直接更新它而不是另建一条。"""
        item = await find_correction_target(
            session,
            group_id=candidate.group_id,
            sender_id=candidate.sender_id,
            reply_to_message_id=candidate.reply_to_message_id,
            text=candidate.text,
            is_wording_trusted=not candidate.is_direct,
            now=now,
        )
        if item is None:
            return None
        return RelatedItem(item.id, item.title, item.summary or "", item.start_at, item.deadline_at, item.location)

    @staticmethod
    async def _load_reply_texts(session: AsyncSession, messages: list[RawMessage]) -> dict[str, str]:
        texts: dict[str, str] = {}
        for message in messages:
            reply_id = message.reply_to_message_id
            if reply_id and reply_id not in texts:
                replied = await raw_message_dao.get_by_message_id(session, message.group_id, reply_id)
                texts[reply_id] = replied.plain_text if replied else ""
        return texts

    @staticmethod
    def _count(stats: PipelineStats, change: UpsertChange) -> None:
        match change:
            case UpsertChange.CREATED:
                stats.created += 1
            case UpsertChange.MERGED:
                stats.merged += 1
            case UpsertChange.RESCHEDULED:
                stats.rescheduled += 1
            case _:
                stats.skipped += 1
