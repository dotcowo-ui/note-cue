"""OneBot 11 协议相关常量。

动作名在 LuckyLilliaBot 源码 src/onebot11/action/types.ts 中均已核对（2026-11-21，v8.3.2）。
"""

from enum import StrEnum

from note_cue.consts.time_consts import MILLIS_PER_DAY


class ActionName(StrEnum):
    """本项目用到的 OneBot 动作名。"""

    GET_LOGIN_INFO = "get_login_info"
    GET_STATUS = "get_status"
    GET_GROUP_LIST = "get_group_list"
    GET_GROUP_MSG_HISTORY = "get_group_msg_history"
    GET_GROUP_NOTICE = "_get_group_notice"
    GET_FORWARD_MSG = "get_forward_msg"
    SEND_PRIVATE_MSG = "send_private_msg"


class PostType(StrEnum):
    """OneBot 事件的 post_type。"""

    MESSAGE = "message"
    NOTICE = "notice"
    REQUEST = "request"
    META_EVENT = "meta_event"


META_EVENT_HEARTBEAT = "heartbeat"
RESPONSE_STATUS_OK = "ok"
RETCODE_OK = 0

AUTH_HEADER = "Authorization"
AUTH_SCHEME = "Bearer"

ACTION_TIMEOUT_SECONDS = 15.0
EVENT_QUEUE_SIZE = 1000
"""已收到、尚未处理的事件上限；队列满时丢弃最旧的事件并计数告警，接收循环不阻塞，保证动作响应总能读到。"""
EVENT_DROP_LOG_INTERVAL = 100
"""事件队列满时每丢弃这么多条记一次告警（首条必记），避免积压时刷屏。"""
RECONNECT_INITIAL_DELAY_SECONDS = 1.0
RECONNECT_MAX_DELAY_SECONDS = 60.0
RECONNECT_BACKOFF_FACTOR = 2.0
ON_CONNECTED_RETRY_INITIAL_DELAY_SECONDS = 1.0
ON_CONNECTED_RETRY_MAX_DELAY_SECONDS = 60.0
"""连上后的初始化（登录信息、群列表、补漏）失败时按指数退避重试，直到成功或连接断开。"""

HISTORY_FETCH_COUNT = 50
"""补漏时每次 ``get_group_msg_history`` 请求的条数（一页）。"""
HISTORY_BACKFILL_MAX_MESSAGES = 1000
"""补漏往回翻页时每个群最多取的消息条数；到上限仍没接上同步游标就告警「有缺口」。"""
HISTORY_BACKFILL_MAX_SPAN_MILLIS = MILLIS_PER_DAY
"""补漏往回翻页的时间跨度上限：取到的最早消息早于此刻减去该跨度就停。"""
HISTORY_BACKFILL_MAX_PAGES = HISTORY_BACKFILL_MAX_MESSAGES // HISTORY_FETCH_COUNT + 1
"""翻页次数的硬上限：即使实现的分页行为异常（每页条数很少等）也不会无限请求。"""
