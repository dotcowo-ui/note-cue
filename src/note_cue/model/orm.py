"""SQLAlchemy ORM 模型（DO 层）。时间字段统一为毫秒时间戳整数，避免 SQLite 丢失时区。"""

from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.engine.default import DefaultExecutionContext
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from note_cue.consts.bulk_consts import FeedbackSource
from note_cue.consts.group_consts import DEFAULT_GROUP_TIER
from note_cue.consts.item_consts import FINGERPRINT_LENGTH, ItemStatus
from note_cue.consts.setting_consts import SETTING_KEY_LENGTH

SHORT_STRING_LENGTH = 32
NAME_LENGTH = 128
MESSAGE_ID_LENGTH = 64
DEDUP_KEY_LENGTH = 160


def _same_as_create(context: DefaultExecutionContext) -> int:
    """插入默认值：与同一行的 ``gmt_create`` 相同。"""
    return context.get_current_parameters()["gmt_create"]


class Base(DeclarativeBase):
    """所有 ORM 模型的基类。"""


class GroupInfo(Base):
    """群信息与分级。"""

    __tablename__ = "group_info"

    group_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(NAME_LENGTH), default="")
    note: Mapped[str] = mapped_column(String(NAME_LENGTH), default="")
    """自己写的群备注（如「班级群」），发给模型时代替真实群名。"""
    tier: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH), default=DEFAULT_GROUP_TIER)
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class RawMessage(Base):
    """原始群消息与群公告。"""

    __tablename__ = "raw_message"
    __table_args__ = (
        UniqueConstraint("group_id", "message_id", name="uq_raw_message_group_message"),
        Index("idx_raw_message_pending", "is_processed", "prefilter_result", "sent_at"),
        Index("idx_raw_message_group_sent", "group_id", "sent_at"),
        Index("idx_raw_message_group_sender_sent", "group_id", "sender_id", "sent_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[str] = mapped_column(String(MESSAGE_ID_LENGTH))
    message_seq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sender_id: Mapped[int] = mapped_column(BigInteger)
    sender_name: Mapped[str] = mapped_column(String(NAME_LENGTH), default="")
    """发送者群名片，没有则为 QQ 昵称；用于看板与邮件展示（昵称不视为敏感信息）。"""
    sent_at: Mapped[int] = mapped_column(BigInteger)
    segments: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    plain_text: Mapped[str] = mapped_column(Text, default="")
    reply_to_message_id: Mapped[str | None] = mapped_column(String(MESSAGE_ID_LENGTH), nullable=True)
    is_at_me: Mapped[bool] = mapped_column(Boolean, default=False)
    is_at_all: Mapped[bool] = mapped_column(Boolean, default=False)
    is_announcement: Mapped[bool] = mapped_column(Boolean, default=False)
    prefilter_result: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    is_processed: Mapped[bool] = mapped_column(Boolean, default=False)
    llm_request_failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    """判断这条消息时模型请求失败的轮数；达到上限后降级处理。"""
    retry_after: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """模型请求失败后，不早于这个时刻再判断；None 表示随时可以处理。"""
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class SyncCursor(Base):
    """每个群的同步进度：最大已见消息序号与最新公告时间，用于补漏。"""

    __tablename__ = "sync_cursor"

    group_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    last_message_seq: Mapped[int] = mapped_column(BigInteger, default=0)
    last_notice_at: Mapped[int] = mapped_column(BigInteger, default=0)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class NoticeItem(Base):
    """整理出的事务。"""

    __tablename__ = "notice_item"
    __table_args__ = (
        Index("idx_notice_item_fingerprint", "fingerprint"),
        Index("idx_notice_item_status_create", "status", "gmt_create"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(NAME_LENGTH))
    summary: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    start_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    deadline_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    location: Mapped[str | None] = mapped_column(String(NAME_LENGTH), nullable=True)
    action_required: Mapped[str | None] = mapped_column(Text, nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    is_relevant: Mapped[bool] = mapped_column(Boolean, default=True)
    is_direct: Mapped[bool] = mapped_column(Boolean, default=False)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    urgency: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    status: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH), default=ItemStatus.PENDING)
    fingerprint: Mapped[str] = mapped_column(String(FINGERPRINT_LENGTH))
    source_text: Mapped[str] = mapped_column(Text, default="")
    """首个来源的脱敏文本，供看板展示与反馈 few-shot 使用。"""
    group_id: Mapped[int] = mapped_column(BigInteger)
    reschedule_count: Mapped[int] = mapped_column(Integer, default=0)
    previous_start_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    previous_deadline_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """最近一次改期之前的开始 / 截止时间，看板与日历用来显示「原定时间」。没改过期则为空。"""
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)

    sources: Mapped[list["ItemSource"]] = relationship(back_populates="item", cascade="all, delete-orphan")


class ItemSource(Base):
    """事务与原始消息的多对多关系，用于溯源。"""

    __tablename__ = "item_source"

    item_id: Mapped[int] = mapped_column(ForeignKey("notice_item.id", ondelete="CASCADE"), primary_key=True)
    raw_message_id: Mapped[int] = mapped_column(ForeignKey("raw_message.id", ondelete="CASCADE"), primary_key=True)
    gmt_create: Mapped[int] = mapped_column(BigInteger)

    item: Mapped[NoticeItem] = relationship(back_populates="sources")
    raw_message: Mapped[RawMessage] = relationship()


class Feedback(Base):
    """看板上的人工反馈，同时作为 few-shot 样例来源。"""

    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("notice_item.id", ondelete="CASCADE"), index=True)
    verdict: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    source_text: Mapped[str] = mapped_column(Text)
    expected: Mapped[dict[str, Any]] = mapped_column(JSON)
    source: Mapped[str] = mapped_column(
        String(SHORT_STRING_LENGTH), default=FeedbackSource.SINGLE, server_default=FeedbackSource.SINGLE.value
    )
    """反馈来源（``FeedbackSource``）；few-shot 只取单条人工反馈，批量操作产生的不进 prompt。"""
    gmt_create: Mapped[int] = mapped_column(BigInteger)


class BulkBatch(Base):
    """一次批量操作，用于在限时内撤销。"""

    __tablename__ = "bulk_batch"
    __table_args__ = (Index("idx_bulk_batch_create", "gmt_create"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    verdict: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    changed_count: Mapped[int] = mapped_column(Integer, default=0)
    """实际改变了状态的事务数（已是目标状态的不算）。"""
    remaining_count: Mapped[int] = mapped_column(Integer, default=0)
    """「选择全部符合条件的」超过单次上限时，这一批之外还剩多少条没处理。"""
    undone_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """撤销时刻；None 表示没有撤销过。"""
    restored_count: Mapped[int] = mapped_column(Integer, default=0)
    """撤销时实际恢复的事务数（之后又被改过的不恢复）。"""
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class BulkBatchItem(Base):
    """批量操作里的一条事务：操作前的状态、操作后的状态与修改时间，撤销时据此判断之后有没有再被改过。"""

    __tablename__ = "bulk_batch_item"

    batch_id: Mapped[int] = mapped_column(ForeignKey("bulk_batch.id", ondelete="CASCADE"), primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("notice_item.id", ondelete="CASCADE"), primary_key=True)
    previous_status: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    previous_is_relevant: Mapped[bool] = mapped_column(Boolean)
    applied_status: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    applied_is_relevant: Mapped[bool] = mapped_column(Boolean)
    applied_modified: Mapped[int] = mapped_column(BigInteger)
    """操作写入的 ``gmt_modified``；撤销时事务的状态与修改时间都还是这一组值，才说明之后没人动过。"""
    feedback_id: Mapped[int | None] = mapped_column(ForeignKey("feedback.id", ondelete="SET NULL"), nullable=True)
    """这次操作记下的反馈；撤销时一并删掉，事务回到操作前的样子。"""


class LlmUsage(Base):
    """每次模型调用的用量与估算费用（微美元整数，避免浮点误差）。"""

    __tablename__ = "llm_usage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    day: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH), index=True)
    model: Mapped[str] = mapped_column(String(NAME_LENGTH))
    cache_hit_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_miss_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_micro_usd: Mapped[int] = mapped_column(BigInteger, default=0)
    is_success: Mapped[bool] = mapped_column(Boolean, default=True)
    gmt_create: Mapped[int] = mapped_column(BigInteger)


class NotificationLog(Base):
    """推送记录；``dedup_key`` 唯一，保证同一提醒不会重复发送。

    发送前先插入（或改回）``pending`` 记录占住去重键，占到才发，发完改成 ``sent`` / ``failed``；
    同一个键只有一行，失败重试在原行上累加 ``attempts``。
    """

    __tablename__ = "notification_log"
    __table_args__ = (Index("idx_notification_log_item", "item_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dedup_key: Mapped[str] = mapped_column(String(DEDUP_KEY_LENGTH), unique=True)
    item_id: Mapped[int | None] = mapped_column(ForeignKey("notice_item.id", ondelete="SET NULL"), nullable=True)
    channel: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    kind: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    result: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    error: Mapped[str] = mapped_column(Text, default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="1")
    """已经尝试发送的次数；排队待发的记录为 0。"""
    claimed_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """开始发送（占用）的时刻；排队待发、或已有结果时为 None。"""
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger, default=_same_as_create)
    """最近一次状态变化的时刻；插入时不给就与 ``gmt_create`` 相同。"""


class AppSetting(Base):
    """看板可修改的运行设置（键值对）。密钥类设置用 SecretBox 加密后存值，看板口令只存 scrypt 哈希。"""

    __tablename__ = "app_setting"

    key: Mapped[str] = mapped_column(String(SETTING_KEY_LENGTH), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)
