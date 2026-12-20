"""维护：全量重新整理（范围、保留人工处理项、不推送、预算暂停与继续、并发互斥、中断）与整理现有事务（判重、保守性、归档）。"""

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from note_cue.clock import now_millis
from note_cue.consts.item_consts import FeedbackVerdict, ItemStatus, Urgency
from note_cue.consts.llm_consts import MICRO_USD_PER_USD
from note_cue.consts.maintenance_consts import (
    TIDY_UNTIMED_WINDOW_MILLIS,
    MaintenanceNotice,
    MaintenanceStatus,
    PauseReason,
)
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.notify_consts import NotifyChannel
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR, MILLIS_PER_MINUTE
from note_cue.dao import maintenance_dao
from note_cue.dao.maintenance_dao import ItemSourceRow, TidyItemRow
from note_cue.manager.llm_client import LlmCompletion
from note_cue.model.orm import Feedback, ItemSource, MaintenanceJob, NoticeItem, NotificationLog, RawMessage
from note_cue.service.classify_service import ClassifyService, estimate_cost_micro_usd
from note_cue.service.item_service import ItemService
from note_cue.service.maintenance_service import MaintenanceService, build_reorganize_scope, find_duplicate_clusters
from note_cue.service.notify_service import NotifyService
from note_cue.service.pipeline import Pipeline
from tests.conftest import CLASS_GROUP, NOTICE_GROUP
from tests.fakes import DEFAULT_JUDGEMENT, LlmError, RuleCompleter, ScriptedCompleter, completion
from tests.test_notify_service import RecordingNotifier

TZ = ZoneInfo("Asia/Shanghai")
SENDER = 800000011
OTHER_SENDER = 800000012
CALL_COST_MICRO_USD = estimate_cost_micro_usd(completion("{}"))
REJUDGED = {**DEFAULT_JUDGEMENT, "title": "重判后的班会"}


class Budget:
    """可在测试中途修改的每日预算（美元）。"""

    def __init__(self, usd: Decimal) -> None:
        self.usd = usd

    async def __call__(self) -> Decimal:
        return self.usd

    def allow_calls(self, calls: int) -> None:
        self.usd = Decimal(calls * CALL_COST_MICRO_USD) / MICRO_USD_PER_USD


class GatedCompleter(RuleCompleter):
    """每次调用都要等测试放行：用来让重新整理停在「进行中」。"""

    def __init__(self, rules: dict) -> None:
        super().__init__(rules)
        self.gate = asyncio.Event()
        self.entered = asyncio.Event()

    async def complete_json(self, system_prompt: str, user_prompt: str) -> LlmCompletion:
        self.entered.set()
        await self.gate.wait()
        return await super().complete_json(system_prompt, user_prompt)


@dataclass
class Env:
    session_factory: object
    service: MaintenanceService
    pipeline: Pipeline
    notifiers: list[RecordingNotifier]
    completer: RuleCompleter
    budget: Budget


def _env(session_factory, profile, completer: RuleCompleter | None = None, budget: Decimal = Decimal("1")) -> Env:
    completer = completer or RuleCompleter({"班会": REJUDGED})
    budget_provider = Budget(budget)
    notifiers = [RecordingNotifier(), RecordingNotifier(channel=NotifyChannel.EMAIL)]
    classify = ClassifyService(session_factory, completer, profile, Decimal("0"), TZ, budget_provider)
    items = ItemService(session_factory, TZ)
    pipeline = Pipeline(session_factory, classify, items, NotifyService(session_factory, notifiers, TZ), 0)
    service = MaintenanceService(session_factory, pipeline, classify, items, budget_provider, TZ, 0)
    return Env(session_factory, service, pipeline, notifiers, completer, budget_provider)


async def _message(
    session_factory,
    message_id: str,
    text: str,
    *,
    sent_at: int,
    prefilter: PrefilterResult = PrefilterResult.DIRECT,
    sender: int = SENDER,
) -> int:
    async with session_factory() as session:
        raw = RawMessage(
            group_id=CLASS_GROUP,
            message_id=message_id,
            sender_id=sender,
            sent_at=sent_at,
            segments=[],
            plain_text=text,
            is_at_all=prefilter == PrefilterResult.DIRECT,
            prefilter_result=prefilter,
            is_processed=True,
            gmt_create=sent_at,
            gmt_modified=sent_at,
        )
        session.add(raw)
        await session.commit()
        return raw.id


async def _item(
    session_factory,
    title: str,
    sources: Iterable[int] = (),
    *,
    status: ItemStatus = ItemStatus.PENDING,
    group_id: int = CLASS_GROUP,
    start_at: int | None = None,
    deadline_at: int | None = None,
    gmt_create: int | None = None,
    feedback: bool = False,
    location: str | None = None,
) -> int:
    now = now_millis()
    async with session_factory() as session:
        item = NoticeItem(
            title=title,
            category="meeting",
            urgency=Urgency.DIGEST,
            status=status,
            fingerprint=title,
            group_id=group_id,
            confidence=0.9,
            start_at=start_at,
            deadline_at=deadline_at,
            location=location,
            gmt_create=gmt_create if gmt_create is not None else now,
            gmt_modified=now,
        )
        session.add(item)
        await session.flush()
        session.add_all(ItemSource(item_id=item.id, raw_message_id=raw_id, gmt_create=now) for raw_id in sources)
        if feedback:
            session.add(
                Feedback(item_id=item.id, verdict=FeedbackVerdict.RELEVANT, source_text="", expected={}, gmt_create=now)
            )
        await session.commit()
        return item.id


async def _items(session_factory) -> dict[int, NoticeItem]:
    async with session_factory() as session:
        return {item.id: item for item in await session.scalars(select(NoticeItem))}


async def _job(session_factory) -> MaintenanceJob:
    async with session_factory() as session:
        return await session.scalar(select(MaintenanceJob).order_by(MaintenanceJob.id.desc()))


async def _log_count(session_factory) -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(NotificationLog)) or 0)


async def _seed_mixed(session_factory) -> dict[str, int]:
    """三条自动事务、三条人工处理过的事务、一条来源消息已不在库里的自动事务。"""
    base = now_millis() - 3 * MILLIS_PER_DAY
    ids: dict[str, int] = {}
    msg_auto_a = await _message(session_factory, "a", "@全体成员 周三开班会", sent_at=base)
    discussion = await _message(
        session_factory, "a2", "收到", sent_at=base + 1, prefilter=PrefilterResult.DROPPED_NOISE, sender=OTHER_SENDER
    )
    msg_auto_b = await _message(session_factory, "b", "@全体成员 周四开班会", sent_at=base + MILLIS_PER_HOUR)
    msg_shared = await _message(session_factory, "c", "@全体成员 周五开班会", sent_at=base + 2 * MILLIS_PER_HOUR)
    msg_confirmed = await _message(session_factory, "d", "@全体成员 期末考试", sent_at=base + 3 * MILLIS_PER_HOUR)
    msg_ignored = await _message(session_factory, "e", "@全体成员 二手交易", sent_at=base + 4 * MILLIS_PER_HOUR)
    msg_feedback = await _message(session_factory, "f", "@全体成员 讲座", sent_at=base + 5 * MILLIS_PER_HOUR)
    ids["auto_a"] = await _item(session_factory, "自动A", [msg_auto_a, discussion])
    ids["auto_b"] = await _item(session_factory, "自动B", [msg_auto_b], status=ItemStatus.EXPIRED)
    ids["auto_shared"] = await _item(session_factory, "自动共享", [msg_shared])
    ids["confirmed"] = await _item(session_factory, "已确认", [msg_confirmed, msg_shared], status=ItemStatus.CONFIRMED)
    ids["ignored"] = await _item(session_factory, "已忽略", [msg_ignored], status=ItemStatus.IGNORED)
    ids["feedback"] = await _item(session_factory, "有反馈", [msg_feedback], feedback=True)
    ids["orphan"] = await _item(session_factory, "无来源")
    ids["msg_auto_a"], ids["msg_auto_b"], ids["discussion"] = msg_auto_a, msg_auto_b, discussion
    return ids


# ---------- 范围 ----------


def test_scope_keeps_human_items_and_their_sources() -> None:
    pending, noise = PrefilterResult.DIRECT.value, PrefilterResult.DROPPED_NOISE.value
    sources = [
        ItemSourceRow(1, 10, pending, 100),
        ItemSourceRow(1, 11, noise, 101),
        ItemSourceRow(2, 12, pending, 50),
        ItemSourceRow(3, 12, pending, 50),
        ItemSourceRow(3, 13, pending, 60),
        ItemSourceRow(4, 14, pending, 70),
    ]
    scope = build_reorganize_scope(human_item_ids={3}, all_item_ids={1, 2, 3, 4, 5}, sources=sources)
    # 2 的唯一来源也挂在人工事务 3 上，不能重判；5 没有来源；讨论消息 11 不进队列
    assert scope.delete_item_ids == [1, 4]
    assert scope.messages == [(14, 70), (10, 100)]
    assert scope.kept_item_count == 1 and scope.unrejudgeable_item_count == 2


async def test_preview_counts(session_factory, profile) -> None:
    env = _env(session_factory, profile)
    await _seed_mixed(session_factory)
    preview = await env.service.preview_reorganize()
    assert preview.delete_items == 2 and preview.kept_items == 3 and preview.unrejudgeable_items == 2
    assert preview.messages == 2 and preview.candidates == 2
    assert preview.budget.remaining_micro_usd == MICRO_USD_PER_USD
    assert preview.estimated_cost_micro_usd is None
    # 预览不改数据
    assert len(await _items(session_factory)) == 7


# ---------- 执行 ----------


async def test_reorganize_rejudges_auto_items_silently(session_factory, profile) -> None:
    env = _env(session_factory, profile)
    ids = await _seed_mixed(session_factory)
    before = await _items(session_factory)
    assert await env.service.start_reorganize() == MaintenanceNotice.STARTED
    await env.service.join()

    items = await _items(session_factory)
    for key in ("confirmed", "ignored", "feedback", "auto_shared", "orphan"):
        kept = items[ids[key]]
        assert (kept.title, kept.status, kept.gmt_modified) == (
            before[ids[key]].title,
            before[ids[key]].status,
            before[ids[key]].gmt_modified,
        ), key
    assert ids["auto_a"] not in items and ids["auto_b"] not in items
    rebuilt = [item for item in items.values() if item.id not in before]
    assert rebuilt and all(item.title == "重判后的班会" for item in rebuilt)
    # 新事务的创建时间回填为来源消息的收到时间，不会一次性涌进当天的摘要
    assert min(item.gmt_create for item in rebuilt) < now_millis() - 2 * MILLIS_PER_DAY
    # 整理中不推送
    assert all(notifier.messages == [] for notifier in env.notifiers)
    assert await _log_count(session_factory) == 0
    assert env.completer.calls == 2
    job = await _job(session_factory)
    assert job.status == MaintenanceStatus.DONE and job.done_messages == job.total_messages == 2
    assert job.deleted_items == 2 and job.kept_items == 3 and job.unrejudgeable_items == 2
    async with session_factory() as session:
        assert await maintenance_dao.count_queued(session, job.id) == 0


async def test_nothing_to_reorganize(session_factory, profile) -> None:
    env = _env(session_factory, profile)
    await _item(session_factory, "已确认", status=ItemStatus.CONFIRMED)
    assert await env.service.start_reorganize() == MaintenanceNotice.NOTHING
    assert await _job(session_factory) is None


async def test_budget_exhaustion_pauses_and_resume_finishes(session_factory, profile) -> None:
    env = _env(session_factory, profile)
    env.budget.allow_calls(1)
    ids = await _seed_mixed(session_factory)
    assert await env.service.start_reorganize() == MaintenanceNotice.STARTED
    await env.service.join()
    job = await _job(session_factory)
    assert job.status == MaintenanceStatus.PAUSED and job.pause_reason == PauseReason.BUDGET
    assert job.done_messages == 1 and env.completer.calls == 1
    async with session_factory() as session:
        assert await maintenance_dao.count_queued(session, job.id) == 1
        remaining = await maintenance_dao.list_queued_messages(session, job.id, 10)
    # 按发出时间顺序处理：停下时剩下的是较晚的那条
    assert [message.id for message in remaining] == [ids["msg_auto_b"]]
    # 预算没变：继续也开不起来；开新任务也不行（已有暂停中的任务）
    assert await env.service.resume_reorganize() == MaintenanceNotice.NO_BUDGET
    env.budget.allow_calls(3)
    assert await env.service.start_reorganize() == MaintenanceNotice.BUSY
    assert await env.service.resume_reorganize() == MaintenanceNotice.RESUMED
    await env.service.join()
    job = await _job(session_factory)
    assert job.status == MaintenanceStatus.DONE and job.done_messages == 2 and env.completer.calls == 2
    assert await env.service.resume_reorganize() == MaintenanceNotice.NOT_PAUSED


async def test_no_budget_refuses_to_start(session_factory, profile) -> None:
    env = _env(session_factory, profile, budget=Decimal("0"))
    await _seed_mixed(session_factory)
    assert await env.service.start_reorganize() == MaintenanceNotice.NO_BUDGET
    assert len(await _items(session_factory)) == 7


async def test_only_one_job_at_a_time_and_no_push_while_running(session_factory, profile) -> None:
    completer = GatedCompleter({"班会": REJUDGED})
    env = _env(session_factory, profile, completer)
    await _seed_mixed(session_factory)
    results = await asyncio.gather(env.service.start_reorganize(), env.service.start_reorganize())
    assert sorted(results) == sorted([MaintenanceNotice.STARTED, MaintenanceNotice.BUSY])
    await asyncio.wait_for(completer.entered.wait(), timeout=5)
    assert env.service.is_running
    assert await env.service.start_reorganize() == MaintenanceNotice.BUSY
    assert await env.service.resume_reorganize() == MaintenanceNotice.BUSY
    assert await env.service.tidy() == (MaintenanceNotice.BUSY, None)
    completer.gate.set()
    await env.service.join()
    assert (await _job(session_factory)).status == MaintenanceStatus.DONE
    assert all(notifier.messages == [] for notifier in env.notifiers)


async def test_interrupted_job_can_resume(session_factory, profile) -> None:
    completer = GatedCompleter({"班会": REJUDGED})
    env = _env(session_factory, profile, completer)
    await _seed_mixed(session_factory)
    assert await env.service.start_reorganize() == MaintenanceNotice.STARTED
    await asyncio.wait_for(completer.entered.wait(), timeout=5)
    await env.service.close()
    job = await _job(session_factory)
    assert job.status == MaintenanceStatus.PAUSED and job.pause_reason == PauseReason.INTERRUPTED
    completer.gate.set()
    assert await env.service.resume_reorganize() == MaintenanceNotice.RESUMED
    await env.service.join()
    assert (await _job(session_factory)).status == MaintenanceStatus.DONE


async def test_request_failure_pauses_without_degrading(session_factory, profile) -> None:
    env = _env(session_factory, profile, ScriptedCompleter([LlmError("down")]))
    await _seed_mixed(session_factory)
    assert await env.service.start_reorganize() == MaintenanceNotice.STARTED
    await env.service.join()
    job = await _job(session_factory)
    assert job.status == MaintenanceStatus.PAUSED and job.pause_reason == PauseReason.REQUEST_FAILED
    # 没有降级写入「待确认」事务：剩下的消息都还在队列里
    assert job.done_messages == 0 and job.created_items == 0


async def test_live_pipeline_still_pushes_fresh_messages(session_factory, profile) -> None:
    """重新整理只静默它自己的事务；实时流水线照常推送新消息。"""
    env = _env(session_factory, profile, RuleCompleter({"班会": REJUDGED, "实时": {**REJUDGED, "title": "实时通知"}}))
    await _seed_mixed(session_factory)
    assert await env.service.start_reorganize() == MaintenanceNotice.STARTED
    await env.service.join()
    now = now_millis()
    async with session_factory() as session:
        session.add(
            RawMessage(
                group_id=NOTICE_GROUP,
                message_id="live",
                sender_id=SENDER,
                sent_at=now - MILLIS_PER_MINUTE,
                segments=[],
                plain_text="@全体成员 实时通知",
                is_at_all=True,
                prefilter_result=PrefilterResult.DIRECT,
                gmt_create=now,
                gmt_modified=now,
            )
        )
        await session.commit()
    await env.pipeline.run_once()
    mail = env.notifiers[1]
    assert [message.title for message in mail.messages] == ["【新通知】实时通知"]


# ---------- 整理现有事务 ----------


def _row(item_id: int, title: str, **overrides) -> TidyItemRow:
    values = dict(
        id=item_id,
        group_id=CLASS_GROUP,
        title=title,
        start_at=None,
        deadline_at=None,
        gmt_create=0,
        is_human_handled=False,
    )
    return TidyItemRow(**{**values, **overrides})


def test_duplicate_rules_are_conservative() -> None:
    hour = MILLIS_PER_HOUR
    rows = [
        _row(1, "班会：分组", start_at=10 * hour),
        _row(2, "班会 分组！", start_at=10 * hour),  # 归一化后同标题、同时间 → 重复
        _row(3, "班会：分组", start_at=11 * hour),  # 时间差一小时 → 不合
        _row(4, "班会：分组", start_at=10 * hour, group_id=NOTICE_GROUP),  # 别的群 → 不合
        _row(5, "第3次作业", deadline_at=5 * hour),
        _row(6, "第4次作业", deadline_at=5 * hour),  # 标题只差数字 → 不合
        _row(7, "交材料", gmt_create=0),
        _row(8, "交材料", gmt_create=TIDY_UNTIMED_WINDOW_MILLIS),  # 无时间、窗口内 → 重复
        _row(9, "交材料", gmt_create=TIDY_UNTIMED_WINDOW_MILLIS + 1),  # 与组首条超出窗口 → 不合（不做传递）
        _row(10, "开会", start_at=hour),
        _row(11, "开会"),  # 一条有时间一条没有 → 不合
    ]
    clusters = find_duplicate_clusters(rows)
    assert sorted((cluster.keeper.id, [member.id for member in cluster.members]) for cluster in clusters) == [
        (1, [2]),
        (7, [8]),
    ]


def test_human_item_is_never_merged_away() -> None:
    rows = [
        _row(1, "班会", start_at=MILLIS_PER_HOUR),
        _row(2, "班会", start_at=MILLIS_PER_HOUR, is_human_handled=True),
        _row(3, "班会", start_at=MILLIS_PER_HOUR, is_human_handled=True),
    ]
    [cluster] = find_duplicate_clusters(rows)
    assert cluster.keeper.id == 2 and [member.id for member in cluster.members] == [1]
    # 组里全是人工事务：不合并
    assert find_duplicate_clusters(rows[1:]) == []


async def test_tidy_merges_and_archives(session_factory, profile) -> None:
    env = _env(session_factory, profile)
    now = now_millis()
    future = now + MILLIS_PER_DAY
    msg1 = await _message(session_factory, "1", "@全体成员 班会", sent_at=now - MILLIS_PER_HOUR)
    msg2 = await _message(session_factory, "2", "@全体成员 班会！", sent_at=now - MILLIS_PER_MINUTE)
    msg3 = await _message(session_factory, "3", "@全体成员 班会。", sent_at=now)
    keeper = await _item(session_factory, "班会", [msg1], start_at=future, status=ItemStatus.CONFIRMED)
    auto_dup = await _item(session_factory, "班会！", [msg2], start_at=future, location="A301")
    auto_dup2 = await _item(session_factory, "班 会", [msg3], start_at=future)
    other_time = await _item(session_factory, "班会", start_at=future + MILLIS_PER_HOUR)
    expired = await _item(session_factory, "旧讲座", start_at=now - MILLIS_PER_DAY)
    ignored_old = await _item(session_factory, "旧忽略", start_at=now - MILLIS_PER_DAY, status=ItemStatus.IGNORED)

    preview = await env.service.preview_tidy()
    assert (preview.merged_items, preview.keeper_items, preview.archived_items) == (2, 1, 1)
    assert len(await _items(session_factory)) == 6  # 试算不改数据

    notice, job_id = await env.service.tidy()
    assert notice == MaintenanceNotice.STARTED and job_id is not None
    items = await _items(session_factory)
    assert auto_dup not in items and auto_dup2 not in items and other_time in items
    # 人工确认的保留方一个字也不改（不补地点），来源消息挂过来
    assert items[keeper].location is None and items[keeper].status == ItemStatus.CONFIRMED
    async with session_factory() as session:
        sources = set(await session.scalars(select(ItemSource.raw_message_id).where(ItemSource.item_id == keeper)))
    assert sources == {msg1, msg2, msg3}
    assert items[expired].status == ItemStatus.EXPIRED and items[ignored_old].status == ItemStatus.IGNORED
    job = await env.service.get_job(job_id)
    assert (job.deleted_items, job.merged_items, job.archived_items) == (2, 1, 1)
    assert all(notifier.messages == [] for notifier in env.notifiers)
    # 再跑一遍没有可整理的
    again = await env.service.preview_tidy()
    assert (again.merged_items, again.archived_items) == (0, 0)


async def test_tidy_auto_keeper_fills_blanks(session_factory, profile) -> None:
    env = _env(session_factory, profile)
    future = now_millis() + MILLIS_PER_DAY
    first = await _item(session_factory, "讲座", start_at=future)
    await _item(session_factory, "讲座", start_at=future, location="报告厅")
    await env.service.tidy()
    items = await _items(session_factory)
    assert list(items) == [first] and items[first].location == "报告厅"
