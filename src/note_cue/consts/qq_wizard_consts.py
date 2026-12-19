"""「QQ 接入」页的步骤引导：步骤与每一步的状态。

页面按「连接 LLBot → Auth Token → 选择登录设备 → 登录 → 完成」排列，服务端根据 LLBot 的当前状态算出
「当前步骤」，只展开这一步；用户可以用查询参数 ``step`` 回看已完成的某一步，取值走本枚举白名单。
"""

from enum import StrEnum


class QqWizardStep(StrEnum):
    """接入步骤，按先后顺序声明（顺序即页面上的顺序）。"""

    CONNECT = "connect"
    """连接 LLBot：管理接口可达，且管理口令可用。"""
    TOKEN = "token"  # noqa: S105 -- 步骤名，不是口令
    """填写 Auth Token，并等 LLBot 校验通过。"""
    DEVICE = "device"
    """选择 LLBot 模拟的 QQ 客户端类型。"""
    LOGIN = "login"
    """扫码或账号密码登录 QQ。"""
    DONE = "done"
    """已登录，开始接收群消息。"""


class QqStepStatus(StrEnum):
    """一步在页面上的状态。"""

    DONE = "done"
    """已完成：折叠成一行摘要，可回看修改。"""
    CURRENT = "current"
    """当前要做的一步。"""
    LOCKED = "locked"
    """前面的步骤还没完成，暂时不能做。"""


MANAGED_WHILE_ONLINE_STEPS = frozenset({QqWizardStep.TOKEN, QqWizardStep.DEVICE})
"""已登录时，这些步骤的修改入口放在完成页的「管理」区域里，而不是展开原来的步骤。"""
