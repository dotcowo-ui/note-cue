"""看板「维护」：全量重新整理（清掉自动事务后重判来源消息）与整理现有事务（合并重复、归档过期，不调模型）。

重新整理的范围与规则：
- 人工处理过的事务（有反馈记录，或处于已确认 / 已忽略）保留不动，它们的来源消息也不再重判；
- 其余自动生成的事务，来源消息还在库里的，删掉事务、把其中需要判断的消息（预筛结果属于待处理一类，
  群内讨论不算）排进队列，后台分批重新走「聚合 → 模型判断 → 事务整理」；
- 来源消息已不在库里的自动事务无法重判，保留不动并在页面上如实说明。

整理过程中产生或改动的事务一律不推送（不排即时推送）；新建事务的创建时间回填为来源消息的收到时间，
每日摘要按创建时间取最近 24 小时，所以旧消息重建出的事务不会一次性涌进当天的摘要。
受每日模型预算约束：每判断一个候选前检查当天剩余预算，用完就暂停，剩余消息留在队列里，之后可以继续。
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import day_key, now_millis
from note_cue.consts.item_consts import UpsertChange
from note_cue.consts.llm_consts import MAX_CLASSIFY_ATTEMPTS, MICRO_USD_PER_USD
from note_cue.consts.maintenance_consts import (
    RECENT_JOB_LIMIT,
    REORGANIZE_BATCH_SIZE,
    TIDY_UNTIMED_WINDOW_MILLIS,
    MaintenanceKind,
    MaintenanceNotice,
    MaintenanceStatus,
    PauseReason,
)
from note_cue.consts.message_consts import PENDING_RESULTS
from note_cue.dao import item_dao, llm_usage_dao, maintenance_dao
from note_cue.dao.database import SessionFactory
from note_cue.dao.maintenance_dao import TidyItemRow
from note_cue.model.orm import MaintenanceJob, NoticeItem
from note_cue.model.schemas import Candidate
from note_cue.service.aggregate_service import aggregate
from note_cue.service.classify_service import (
    FAILURE_BUDGET_EXCEEDED,
    FAILURE_NOT_CONFIGURED,
    ClassifyOutcome,
    ClassifyService,
)
from note_cue.service.item_service import ItemChangeHook, ItemService, fingerprint
from note_cue.service.pipeline import Pipeline

logger = logging.getLogger(__name__)

BudgetProvider = Callable[[], Awaitable[Decimal]]


@dataclass(frozen=True, slots=True)
class BudgetView:
    """今日模型预算（微美元）。"""

    budget_micro_usd: int
    spent_micro_usd: int
    average_call_micro_usd: int | None
    """历史上每次调用的平均费用，用来粗估重新整理的花费；还没有调用记录时为 None。"""

    @property
    def remaining_micro_usd(self) -> int:
        """今日剩余预算，不小于 0。"""
        return max(self.budget_micro_usd - self.spent_micro_usd, 0)


@dataclass(frozen=True, slots=True)
class ReorganizeScope:
    """重新整理的范围：要删除的自动事务与要重判的消息。"""

    delete_item_ids: list[int]
    kept_item_count: int
    """人工处理过、保留不动的事务数。"""
    unrejudgeable_item_count: int
    """来源消息已不在库里、无法重判而保留的自动事务数。"""
    messages: list[tuple[int, int]]
    """要重判的 (消息 id, 发出时间)，按发出时间升序。"""


@dataclass(frozen=True, slots=True)
class ReorganizePreview:
    """确认页展示的影响范围与预算。"""

    delete_items: int
    kept_items: int
    unrejudgeable_items: int
    messages: int
    candidates: int
    """预计交给模型判断的候选数：每个候选至少调用一次模型，返回无效 JSON 时最多到 ``max_calls_per_candidate`` 次。"""
    oldest_sent_at: int | None
    newest_sent_at: int | None
    budget: BudgetView
    max_calls_per_candidate: int = MAX_CLASSIFY_ATTEMPTS

    @property
    def estimated_cost_micro_usd(self) -> int | None:
        """按历史平均单次费用粗估的花费；没有调用记录时为 None。"""
        average = self.budget.average_call_micro_usd
        return None if average is None else average * self.candidates


@dataclass(frozen=True, slots=True)
class TidyResult:
    """整理现有事务的结果。"""

    merged_items: int
    """被合并掉（删除）的重复事务数。"""
    keeper_items: int
    """吸收了重复项的保留方事务数。"""
    archived_items: int


@dataclass(frozen=True, slots=True)
class MaintenanceOverview:
    """维护页数据。"""

    reorganize_job: MaintenanceJob | None
    """进行中 / 暂停中的重新整理；没有时为最近一次已完成的，都没有时为 None。"""
    is_reorganize_running: bool
    """本进程里确实有后台任务在跑（库里是「进行中」但进程已重启的，视为中断）。"""
    queued_messages: int
    recent_jobs: list[MaintenanceJob]
    budget: BudgetView


@dataclass(slots=True)
class _BatchOutcome:
    processed: int = 0
    pause_reason: PauseReason | None = None
    finished: bool = False


@dataclass(slots=True)
class _TidyCluster:
    keeper: TidyItemRow
    members: list[TidyItemRow] = field(default_factory=list)


def _pause_reason(outcome: ClassifyOutcome) -> PauseReason | None:
    """模型没给出判断时是否要暂停：预算用完、没配 Key、请求失败都暂停；返回无效 JSON 与实时流水线一样降级写入。"""
    if outcome.judgement is not None:
        return None
    if outcome.failure_reason == FAILURE_BUDGET_EXCEEDED:
        return PauseReason.BUDGET
    if outcome.failure_reason == FAILURE_NOT_CONFIGURED:
        return PauseReason.NOT_CONFIGURED
    if outcome.is_transient:
        return PauseReason.REQUEST_FAILED
    return None


def build_reorganize_scope(
    human_item_ids: set[int], all_item_ids: set[int], sources: list[maintenance_dao.ItemSourceRow]
) -> ReorganizeScope:
    """按人工处理情况与来源消息划定重新整理的范围（纯函数，便于测试）。

    Args:
        human_item_ids: 人工处理过的事务。
        all_item_ids: 全部事务。
        sources: 全部事务的来源关联。
    """
    protected = {row.raw_message_id for row in sources if row.item_id in human_item_ids}
    pending = {result.value for result in PENDING_RESULTS}
    rejudgeable: dict[int, dict[int, int]] = {}
    for row in sources:
        is_rejudgeable = (
            row.item_id not in human_item_ids
            and row.prefilter_result in pending
            and row.raw_message_id not in protected
        )
        if is_rejudgeable:
            rejudgeable.setdefault(row.item_id, {})[row.raw_message_id] = row.sent_at
    auto_item_ids = all_item_ids - human_item_ids
    delete_item_ids = sorted(item_id for item_id in auto_item_ids if rejudgeable.get(item_id))
    messages: dict[int, int] = {}
    for item_id in delete_item_ids:
        messages.update(rejudgeable[item_id])
    ordered = sorted(messages.items(), key=lambda pair: (pair[1], pair[0]))
    return ReorganizeScope(
        delete_item_ids=delete_item_ids,
        kept_item_count=len(human_item_ids & all_item_ids),
        unrejudgeable_item_count=len(auto_item_ids) - len(delete_item_ids),
        messages=ordered,
    )


def _normalized_title(title: str) -> str:
    """判重用的标题：去掉空白与标点、转小写后取哈希（与多群转发去重同一套归一化）。"""
    return fingerprint(title)


def _same_time(left: TidyItemRow, right: TidyItemRow) -> bool:
    """有时间的两条，开始与截止都完全相同才算同一时间；都没有时间的，创建时间相差不超过窗口才算。

    「相近」只对没有时间的事务放宽：有时间的哪怕只差一小时，也可能是同一系列里的不同场次，宁可不合。
    """
    left_times, right_times = (left.start_at, left.deadline_at), (right.start_at, right.deadline_at)
    has_time = any(value is not None for value in left_times)
    if has_time:
        return left_times == right_times
    is_untimed = all(value is None for value in right_times)
    return is_untimed and abs(left.gmt_create - right.gmt_create) <= TIDY_UNTIMED_WINDOW_MILLIS


def find_duplicate_clusters(rows: list[TidyItemRow]) -> list[_TidyCluster]:
    """找出重复事务组（纯函数，便于测试）。

    判重规则（保守，宁可少合）：同一个群、标题归一化后完全相同、时间相同（见 ``_same_time``）。
    保留方：组里最早的人工处理过的事务，没有则最早创建的；人工处理过的事务永远不会被合并掉。

    Returns:
        至少有一个可合并项的组；``members`` 只含要被合并掉的自动事务。
    """
    buckets: dict[tuple[int, str], list[TidyItemRow]] = {}
    for row in rows:
        buckets.setdefault((row.group_id, _normalized_title(row.title)), []).append(row)
    clusters: list[_TidyCluster] = []
    for bucket in buckets.values():
        groups: list[list[TidyItemRow]] = []
        for row in sorted(bucket, key=lambda item: item.id):
            # 只和组里第一条比，不做传递：A≈B、B≈C 不代表 A≈C
            target = next((group for group in groups if _same_time(group[0], row)), None)
            if target is None:
                groups.append([row])
                continue
            target.append(row)
        for group in groups:
            if len(group) < 2:
                continue
            keeper = next((row for row in group if row.is_human_handled), group[0])
            members = [row for row in group if row.id != keeper.id and not row.is_human_handled]
            if members:
                clusters.append(_TidyCluster(keeper, members))
    return clusters


class MaintenanceService:
    """维护服务。同一时间只允许一个维护操作（进程内锁 + 库里的未完成任务检查）。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        pipeline: Pipeline,
        classify: ClassifyService,
        items: ItemService,
        budget_provider: BudgetProvider,
        tz: ZoneInfo,
        window_millis: int,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            pipeline: 流水线：复用候选准备，并用它的锁与实时处理互斥。
            classify / items: 模型判断与事务写入。
            budget_provider: 返回当前每日预算（美元）。
            tz: 本地时区（按本地日期统计当天花费）。
            window_millis: 聚合窗口，用于估算候选数。
        """
        self._session_factory = session_factory
        self._pipeline = pipeline
        self._classify = classify
        self._items = items
        self._budget_provider = budget_provider
        self._tz = tz
        self._window_millis = window_millis
        self._operation_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None

    @property
    def is_running(self) -> bool:
        """本进程里是否有重新整理的后台任务在跑。"""
        return self._task is not None and not self._task.done()

    async def budget(self) -> BudgetView:
        """今日预算、已花费与历史平均单次费用。

        Raises:
            DAOError: 读取用量失败。
        """
        budget = await self._budget_provider()
        async with self._session_factory() as session:
            spent = (await llm_usage_dao.summarize_day(session, day_key(now_millis(), self._tz))).cost_micro_usd
            average = await maintenance_dao.average_call_cost_micro_usd(session)
        return BudgetView(int(budget * MICRO_USD_PER_USD), spent, average)

    async def overview(self) -> MaintenanceOverview:
        """维护页数据。

        Raises:
            DAOError: 数据库读取失败。
        """
        async with self._session_factory() as session:
            job = await maintenance_dao.get_unfinished_job(session, MaintenanceKind.REORGANIZE)
            recent = await maintenance_dao.list_recent_jobs(session, RECENT_JOB_LIMIT)
            if job is None:
                job = next((item for item in recent if item.kind == MaintenanceKind.REORGANIZE), None)
            queued = await maintenance_dao.count_queued(session, job.id) if job is not None else 0
        return MaintenanceOverview(job, self.is_running, queued, recent, await self.budget())

    async def get_job(self, job_id: int) -> MaintenanceJob | None:
        """按 id 取任务。

        Raises:
            DAOError: 数据库读取失败。
        """
        async with self._session_factory() as session:
            return await maintenance_dao.get_job(session, job_id)

    async def preview_reorganize(self) -> ReorganizePreview:
        """确认页：将影响的事务数、将重判的消息数、预计模型调用次数与今日剩余预算。

        Raises:
            DAOError: 数据库读取失败。
        """
        async with self._session_factory() as session:
            scope = await self._scope(session)
            messages = await maintenance_dao.list_messages_by_ids(session, [raw_id for raw_id, _ in scope.messages])
        candidates = aggregate(messages, self._window_millis, {}, {})
        sent_times = [sent_at for _, sent_at in scope.messages]
        return ReorganizePreview(
            delete_items=len(scope.delete_item_ids),
            kept_items=scope.kept_item_count,
            unrejudgeable_items=scope.unrejudgeable_item_count,
            messages=len(scope.messages),
            candidates=len(candidates),
            oldest_sent_at=min(sent_times, default=None),
            newest_sent_at=max(sent_times, default=None),
            budget=await self.budget(),
        )

    async def start_reorganize(self) -> MaintenanceNotice:
        """开始重新整理：一个事务里删掉范围内的自动事务、把来源消息排进队列，然后在后台分批重判。

        Returns:
            给页面的提示：已开始、已有任务（含暂停中的，需先继续）、今日预算已用完、没有可重判的内容。

        Raises:
            DAOError: 数据库读写失败。
        """
        async with self._operation_lock:
            if self.is_running:
                return MaintenanceNotice.BUSY
            if (await self.budget()).remaining_micro_usd <= 0:
                return MaintenanceNotice.NO_BUDGET
            async with self._pipeline.lock, self._session_factory() as session:
                if await maintenance_dao.get_unfinished_job(session, MaintenanceKind.REORGANIZE) is not None:
                    return MaintenanceNotice.BUSY
                scope = await self._scope(session)
                if not scope.messages:
                    return MaintenanceNotice.NOTHING
                now = now_millis()
                job = await maintenance_dao.insert_job(
                    session,
                    MaintenanceJob(
                        kind=MaintenanceKind.REORGANIZE,
                        status=MaintenanceStatus.RUNNING,
                        pause_reason="",
                        total_messages=len(scope.messages),
                        done_messages=0,
                        deleted_items=0,
                        kept_items=scope.kept_item_count,
                        unrejudgeable_items=scope.unrejudgeable_item_count,
                        created_items=0,
                        merged_items=0,
                        archived_items=0,
                        llm_candidates=0,
                        gmt_create=now,
                        gmt_modified=now,
                    ),
                )
                await maintenance_dao.enqueue_messages(session, job.id, scope.messages)
                job.deleted_items = await maintenance_dao.delete_items(session, scope.delete_item_ids)
                await session.commit()
                job_id = job.id
            logger.info(
                "reorganize started, job_id=%d, deleted_items=%d, messages=%d",
                job_id,
                len(scope.delete_item_ids),
                len(scope.messages),
            )
            self._spawn(job_id)
        return MaintenanceNotice.STARTED

    async def resume_reorganize(self) -> MaintenanceNotice:
        """继续暂停（或因进程重启而中断）的重新整理。

        Raises:
            DAOError: 数据库读写失败。
        """
        async with self._operation_lock:
            if self.is_running:
                return MaintenanceNotice.BUSY
            async with self._session_factory() as session:
                job = await maintenance_dao.get_unfinished_job(session, MaintenanceKind.REORGANIZE)
            if job is None:
                return MaintenanceNotice.NOT_PAUSED
            if (await self.budget()).remaining_micro_usd <= 0:
                return MaintenanceNotice.NO_BUDGET
            await self._set_status(job.id, MaintenanceStatus.RUNNING, "")
            logger.info("reorganize resumed, job_id=%d", job.id)
            self._spawn(job.id)
        return MaintenanceNotice.RESUMED

    async def preview_tidy(self) -> TidyResult:
        """确认页：在事务里试跑一遍整理现有事务，统计后回滚，不改任何数据。

        Raises:
            DAOError: 数据库读写失败。
        """
        async with self._session_factory() as session:
            result = await self._tidy(session, now_millis())
            await session.rollback()
        return result

    async def tidy(self) -> tuple[MaintenanceNotice, int | None]:
        """整理现有事务：合并重复、把已过期仍是活跃状态的事务按现有过期规则归档。不调模型、不推送。

        Returns:
            (提示, 结果记录的任务 id)；重新整理正在进行时返回 BUSY 与 None。

        Raises:
            DAOError: 数据库读写失败。
        """
        async with self._operation_lock:
            if self.is_running:
                return MaintenanceNotice.BUSY, None
            async with self._pipeline.lock, self._session_factory() as session:
                now = now_millis()
                result = await self._tidy(session, now)
                job = await maintenance_dao.insert_job(
                    session,
                    MaintenanceJob(
                        kind=MaintenanceKind.TIDY,
                        status=MaintenanceStatus.DONE,
                        pause_reason="",
                        total_messages=0,
                        done_messages=0,
                        deleted_items=result.merged_items,
                        kept_items=0,
                        unrejudgeable_items=0,
                        created_items=0,
                        merged_items=result.keeper_items,
                        archived_items=result.archived_items,
                        llm_candidates=0,
                        gmt_create=now,
                        gmt_modified=now,
                        finished_at=now,
                    ),
                )
                await session.commit()
        logger.info(
            "tidy done, merged=%d, keepers=%d, archived=%d",
            result.merged_items,
            result.keeper_items,
            result.archived_items,
        )
        return MaintenanceNotice.STARTED, job.id

    async def join(self) -> None:
        """等当前的重新整理后台任务结束（正常结束、暂停或出错）；没有任务时立即返回。"""
        task = self._task
        if task is not None:
            await asyncio.wait([task])

    async def close(self) -> None:
        """关闭应用时调用（在数据库引擎释放之前）：停掉后台任务，任务记为「中断」，重启后可在页面上继续。"""
        task = self._task
        self._task = None
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.wait([task])

    async def _scope(self, session: AsyncSession) -> ReorganizeScope:
        human = await maintenance_dao.list_human_handled_item_ids(session)
        all_ids = await maintenance_dao.list_all_item_ids(session)
        sources = await maintenance_dao.list_item_sources(session)
        return build_reorganize_scope(human, all_ids, sources)

    def _spawn(self, job_id: int) -> None:
        self._task = asyncio.create_task(self._run_job(job_id))

    async def _run_job(self, job_id: int) -> None:
        """后台执行：一批批重判，直到队列清空、预算用完或出错。"""
        try:
            while True:
                outcome = await self._process_batch(job_id)
                if outcome.finished:
                    await self._finish(job_id)
                    return
                if outcome.pause_reason is not None:
                    await self._set_status(job_id, MaintenanceStatus.PAUSED, outcome.pause_reason)
                    logger.warning("reorganize paused, job_id=%d, reason=%s", job_id, outcome.pause_reason)
                    return
                if outcome.processed == 0:
                    # 有消息却一个候选都没处理：不会自己好转，停下来避免空转
                    await self._set_status(job_id, MaintenanceStatus.PAUSED, PauseReason.ERROR)
                    logger.error("reorganize made no progress, job_id=%d", job_id)
                    return
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await self._set_status(job_id, MaintenanceStatus.PAUSED, PauseReason.INTERRUPTED)
            raise
        except Exception:  # 后台任务没有调用方接异常：记下来并把任务标成暂停，页面上可以继续
            logger.exception("reorganize failed, job_id=%d", job_id)
            await self._set_status(job_id, MaintenanceStatus.PAUSED, PauseReason.ERROR)

    async def _process_batch(self, job_id: int) -> _BatchOutcome:
        async with self._session_factory() as session:
            messages = await maintenance_dao.list_queued_messages(session, job_id, REORGANIZE_BATCH_SIZE)
        if not messages:
            return _BatchOutcome(finished=True)
        received_at = {message.id: message.gmt_create for message in messages}
        candidates = await self._pipeline.prepare_candidates(messages, now_millis(), wait_for_quiet=False)
        outcome = _BatchOutcome()
        for candidate in candidates:
            if (await self.budget()).remaining_micro_usd <= 0:
                outcome.pause_reason = PauseReason.BUDGET
                return outcome
            judged = await self._classify.classify(candidate)
            outcome.pause_reason = _pause_reason(judged)
            if outcome.pause_reason is not None:
                return outcome
            async with self._pipeline.lock:
                await self._items.upsert(candidate, judged, self._silent_hook(job_id, candidate, received_at))
            outcome.processed += 1
        return outcome

    @staticmethod
    def _silent_hook(job_id: int, candidate: Candidate, received_at: dict[int, int]) -> ItemChangeHook:
        """与事务写入同时提交：移出队列、累加进度、回填新事务的创建时间；不排任何推送。"""

        async def hook(session: AsyncSession, item: NoticeItem | None, change: UpsertChange) -> None:
            now = now_millis()
            dequeued = await maintenance_dao.dequeue_messages(session, job_id, candidate.raw_message_ids)
            if change == UpsertChange.CREATED and item is not None:
                item.gmt_create = max(received_at.get(raw_id, now) for raw_id in candidate.raw_message_ids)
            await maintenance_dao.add_job_counts(
                session,
                job_id,
                now,
                done_messages=dequeued,
                llm_candidates=1,
                created_items=int(change == UpsertChange.CREATED),
                merged_items=int(change in (UpsertChange.MERGED, UpsertChange.RESCHEDULED)),
            )

        return hook

    async def _finish(self, job_id: int) -> None:
        """队列清空：按现有过期规则归档时间已过的事务（重建出的旧事务多半已过期），任务记为完成。"""
        archived = await self._items.expire_items()
        async with self._session_factory() as session:
            now = now_millis()
            await maintenance_dao.add_job_counts(session, job_id, now, archived_items=archived)
            await maintenance_dao.set_job_status(session, job_id, MaintenanceStatus.DONE, "", now)
            await session.commit()
        logger.info("reorganize done, job_id=%d, archived=%d", job_id, archived)

    async def _set_status(self, job_id: int, status: MaintenanceStatus, reason: str) -> None:
        async with self._session_factory() as session:
            await maintenance_dao.set_job_status(session, job_id, status, reason, now_millis())
            await session.commit()

    @staticmethod
    async def _tidy(session: AsyncSession, now: int) -> TidyResult:
        """合并重复、归档过期；调用方决定提交（执行）还是回滚（试跑）。"""
        clusters = find_duplicate_clusters(await maintenance_dao.list_tidy_items(session))
        merged = 0
        for cluster in clusters:
            keeper = await item_dao.get_item(session, cluster.keeper.id)
            if keeper is None:
                continue
            for member in cluster.members:
                loser = await item_dao.get_item(session, member.id)
                if loser is None:
                    continue
                await maintenance_dao.move_sources(session, loser.id, keeper.id, now)
                if not cluster.keeper.is_human_handled:
                    # 自动事务作为保留方时补全空缺字段；人工处理过的保留方一个字也不改
                    keeper.location = keeper.location or loser.location
                    keeper.action_required = keeper.action_required or loser.action_required
                    keeper.summary = keeper.summary or loser.summary
                    keeper.gmt_modified = now
                merged += await maintenance_dao.delete_items(session, [loser.id])
        archived = await item_dao.expire_due(session, now)
        return TidyResult(merged_items=merged, keeper_items=len(clusters), archived_items=archived)
