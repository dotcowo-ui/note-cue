"""补拉的历史消息：照常落库、判断、生成事务，但不即时推送（Bark、邮件、QQ 私聊）；判定边界与来源路径。"""

from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from note_cue.clock import now_millis
from note_cue.consts.maintenance_consts import HISTORY_LAG_MILLIS, HISTORY_LAG_MINUTES
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.notify_consts import NOTICE_POLL_MINUTES, NotifyChannel
from note_cue.consts.time_consts import MILLIS_PER_MINUTE, MILLIS_PER_SECOND
from note_cue.model.orm import NoticeItem, NotificationLog, RawMessage
from note_cue.service.classify_service import ClassifyService
from note_cue.service.history_policy import is_history, is_history_candidate
from note_cue.service.ingest_service import IngestService
from note_cue.service.item_service import ItemService
from note_cue.service.notify_service import NotifyService
from note_cue.service.pipeline import Pipeline
from tests.conftest import CLASS_GROUP, SELF_ID
from tests.fakes import DEFAULT_JUDGEMENT, RuleCompleter
from tests.test_notify_service import RecordingNotifier

TZ = ZoneInfo("Asia/Shanghai")
SENDER = 800000011
BUDGET = Decimal("1")
URGENT = {**DEFAULT_JUDGEMENT, "title": "紧急班会"}
SATURDAY = {**DEFAULT_JUDGEMENT, "title": "周六班会"}


def test_history_boundary() -> None:
    received = now_millis()
    assert not is_history(received - HISTORY_LAG_MILLIS, received)
    assert is_history(received - HISTORY_LAG_MILLIS - 1, received)
    assert not is_history(received, received)
    # 公告最晚要等一个轮询周期才被看到，阈值必须比它长，否则新公告会被当成历史
    assert HISTORY_LAG_MINUTES > NOTICE_POLL_MINUTES


def test_candidate_with_any_fresh_message_is_not_history() -> None:
    assert is_history_candidate([1, 2], fresh_ids={3})
    assert not is_history_candidate([1, 2], fresh_ids={2})
    assert is_history_candidate([1], fresh_ids=set())


def _pipeline(session_factory, profile, notifiers) -> Pipeline:
    classify = ClassifyService(session_factory, RuleCompleter({"周六": SATURDAY, "班会": URGENT}), profile, BUDGET, TZ)
    notify = NotifyService(session_factory, notifiers, TZ)
    return Pipeline(session_factory, classify, ItemService(session_factory, TZ), notify, window_millis=0)


async def _raw(session_factory, message_id: str, sent_at: int, received_at: int) -> None:
    async with session_factory() as session:
        session.add(
            RawMessage(
                group_id=CLASS_GROUP,
                message_id=message_id,
                sender_id=SENDER,
                sent_at=sent_at,
                segments=[],
                plain_text=f"@全体成员 明天开班会 {message_id}",
                is_at_all=True,
                prefilter_result=PrefilterResult.DIRECT,
                gmt_create=received_at,
                gmt_modified=received_at,
            )
        )
        await session.commit()


async def _counts(session_factory) -> tuple[int, int]:
    async with session_factory() as session:
        items = await session.scalar(select(func.count()).select_from(NoticeItem))
        logs = await session.scalar(select(func.count()).select_from(NotificationLog))
    return int(items or 0), int(logs or 0)


async def test_history_message_creates_item_without_push(session_factory, profile) -> None:
    bark, mail = RecordingNotifier(), RecordingNotifier(channel=NotifyChannel.EMAIL)
    pipeline = _pipeline(session_factory, profile, [bark, mail])
    now = now_millis()
    await _raw(session_factory, "old", now - HISTORY_LAG_MILLIS - MILLIS_PER_MINUTE, now)
    stats = await pipeline.run_once()
    assert stats.created == 1 and stats.silenced == 1 and stats.notified == 0
    assert bark.messages == [] and mail.messages == []
    assert await _counts(session_factory) == (1, 0)
    async with session_factory() as session:
        assert (await session.scalar(select(RawMessage))).is_processed


async def test_fresh_message_still_pushed(session_factory, profile) -> None:
    mail = RecordingNotifier(channel=NotifyChannel.EMAIL)
    pipeline = _pipeline(session_factory, profile, [mail])
    now = now_millis()
    # 恰好等于阈值仍算及时收到
    await _raw(session_factory, "edge", now - HISTORY_LAG_MILLIS, now)
    stats = await pipeline.run_once()
    assert stats.created == 1 and stats.silenced == 0 and stats.notified == 1
    assert len(mail.messages) == 1


async def test_backfilled_history_not_pushed_but_recent_backfill_is(session_factory, profile, groups_config) -> None:
    """补漏路径：连上后 get_group_msg_history 取回的消息，按发出时间判定。"""
    ingest = IngestService(session_factory, profile, groups_config)
    await ingest.apply_config_rules()
    ingest.self_id = SELF_ID
    now_seconds = now_millis() // MILLIS_PER_SECOND
    old_seconds = now_seconds - (HISTORY_LAG_MINUTES + 5) * 60

    def message(message_id: int, seconds: int, text: str) -> dict:
        return {
            "message_id": message_id,
            "message_seq": message_id,
            "time": seconds,
            "user_id": SENDER,
            "sender": {"user_id": SENDER, "nickname": "虚构用户"},
            "message": [{"type": "at", "data": {"qq": "all"}}, {"type": "text", "data": {"text": text}}],
        }

    inserted = await ingest.ingest_history(
        CLASS_GROUP, [message(1, old_seconds, " 周五开班会 旧"), message(2, now_seconds, " 周六开班会 新")]
    )
    assert inserted == 2
    mail = RecordingNotifier(channel=NotifyChannel.EMAIL)
    stats = await _pipeline(session_factory, profile, [mail]).run_once()
    assert stats.created == 2 and stats.silenced == 1
    assert [title for title, _, _ in mail.sent] == ["【新通知】周六班会"]


async def test_history_items_still_in_daily_digest(session_factory, profile) -> None:
    """摘要按现有逻辑：取最近 24 小时创建的摘要级 / 立即级事务，历史消息生成的事务也在里面（一封汇总，不刷屏）。"""
    pipeline = _pipeline(session_factory, profile, [])
    now = now_millis()
    await _raw(session_factory, "old", now - HISTORY_LAG_MILLIS - MILLIS_PER_MINUTE, now)
    await pipeline.run_once()
    mail = RecordingNotifier(channel=NotifyChannel.EMAIL)
    assert await NotifyService(session_factory, [mail], TZ).send_digest() == 1
    assert "紧急班会" in mail.messages[0].body
