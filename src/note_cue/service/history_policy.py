"""历史消息判定：登录 / 重连后补拉进来的旧消息照常判断、进看板，但不即时推送。"""

from collections.abc import Collection

from note_cue.consts.maintenance_consts import HISTORY_LAG_MILLIS
from note_cue.model.orm import RawMessage


def is_history(sent_at: int, received_at: int) -> bool:
    """收到时距发出已超过 ``HISTORY_LAG_MILLIS``：补漏、暂缓事件或 LLBot 离线消息带进来的旧消息。

    Args:
        sent_at: 消息发出时间（毫秒）。
        received_at: 本程序收到并落库的时间（毫秒，即 ``raw_message.gmt_create``）。
    """
    return received_at - sent_at > HISTORY_LAG_MILLIS


def is_history_message(message: RawMessage) -> bool:
    """按落库时刻判断一条已落库消息是不是历史消息。"""
    return is_history(message.sent_at, message.gmt_create)


def is_history_candidate(raw_message_ids: Collection[int], fresh_ids: Collection[int]) -> bool:
    """候选里没有一条是及时收到的消息，才算历史候选；夹着新消息（如旧通知后面刚有人更正）照常推送。

    Args:
        raw_message_ids: 候选包含的消息 id。
        fresh_ids: 本轮及时收到（非历史）的消息 id。
    """
    return not any(raw_id in fresh_ids for raw_id in raw_message_ids)
