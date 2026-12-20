"""Service 层业务异常。"""


class ServiceError(Exception):
    """业务处理失败的基类。"""


class ItemNotFoundError(ServiceError):
    """事务不存在。"""


class InvalidInputError(ServiceError):
    """用户输入不合法。"""


class TooManyGroupsError(InvalidInputError):
    """一次批量设置涉及的群数超过上限。"""
