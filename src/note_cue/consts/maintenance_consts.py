"""历史消息判定与看板「维护」（全量重新整理、整理现有事务）相关常量。"""

from enum import StrEnum

from note_cue.consts.time_consts import MILLIS_PER_HOUR, MILLIS_PER_MINUTE

HISTORY_LAG_MINUTES = 30
"""消息发出到被本程序收到（落库）超过这么久，视为补拉来的历史消息：照常判断、进看板，但不即时推送。

登录 / 重连后进来的旧消息有三条路：连上后对每个群调 ``get_group_msg_history`` 补漏、
初始化完成前暂缓的实时事件、LLBot 推来的离线消息；三条路的共同点都是「收到时已经过去很久」，
所以按收到时刻与发出时刻之差判定，不按来源区分。
取值要大于群公告轮询间隔（公告最晚要等一个轮询周期才被看到，新公告不能被误判为历史）。
"""
HISTORY_LAG_MILLIS = HISTORY_LAG_MINUTES * MILLIS_PER_MINUTE


class MaintenanceKind(StrEnum):
    """维护任务类型。"""

    REORGANIZE = "reorganize"
    """全量重新整理：清掉自动生成的事务，来源消息重新交给模型判断。"""
    TIDY = "tidy"
    """只整理现有事务：合并重复、归档过期，不调模型。"""


class MaintenanceStatus(StrEnum):
    """维护任务状态。"""

    RUNNING = "running"
    PAUSED = "paused"
    """因今日模型预算用完、模型未配置或请求失败而暂停，剩余消息留在队列里，可以之后继续。"""
    DONE = "done"


class PauseReason(StrEnum):
    """重新整理暂停的原因。"""

    BUDGET = "budget"
    NOT_CONFIGURED = "not_configured"
    REQUEST_FAILED = "request_failed"
    INTERRUPTED = "interrupted"
    """进程在整理中途退出（重启、升级），重启后需要手动继续。"""
    ERROR = "error"


class MaintenanceNotice(StrEnum):
    """维护页操作后的提示（经查询参数传递，取值走白名单）。"""

    STARTED = "started"
    RESUMED = "resumed"
    BUSY = "busy"
    NOTHING = "nothing"
    NO_BUDGET = "no_budget"
    NOT_PAUSED = "not_paused"


REORGANIZE_BATCH_SIZE = 200
"""重新整理每批从队列取出的消息数；一批内照常聚合，批与批之间释放流水线锁，让实时消息不被长时间卡住。"""
TIDY_UNTIMED_WINDOW_MILLIS = 12 * MILLIS_PER_HOUR
"""两条都没有时间的同群同标题事务，创建时间相差不超过这么久才视为重复；没有时间的重复判定最容易误合，所以收得很紧。"""
MAINTENANCE_REFRESH_SECONDS = 5
"""重新整理进行中时，维护页（有 JS 时）自动刷新进度的间隔。"""
MAX_JOB_ID = 2**31 - 1
"""查询参数里任务 id 的上限。"""
RECENT_JOB_LIMIT = 5
"""维护页列出的最近任务数。"""
