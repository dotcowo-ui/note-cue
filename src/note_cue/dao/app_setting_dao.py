"""app_setting 表数据访问。"""

from collections.abc import Collection

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import AppSetting


@wrap_dao_errors
async def get_value(session: AsyncSession, key: str) -> str | None:
    """读取一个设置项；不存在返回 None。"""
    setting = await session.get(AppSetting, key)
    return setting.value if setting is not None else None


@wrap_dao_errors
async def upsert_value(session: AsyncSession, key: str, value: str, now: int) -> None:
    """新增或更新一个设置项（调用方负责提交）。"""
    setting = await session.get(AppSetting, key)
    if setting is None:
        session.add(AppSetting(key=key, value=value, gmt_create=now, gmt_modified=now))
        return
    setting.value = value
    setting.gmt_modified = now


@wrap_dao_errors
async def list_values(session: AsyncSession, keys: Collection[str] | None = None) -> dict[str, str]:
    """读取设置项的键和值（不取其余列）。

    Args:
        keys: 只读这些键；None 表示全部。邮件模板最长 64 KB、密钥是密文，只需要外观偏好时不要读全表。
    """
    statement = select(AppSetting.key, AppSetting.value)
    if keys is not None:
        statement = statement.where(AppSetting.key.in_(sorted(keys)))
    result = await session.execute(statement)
    return {key: value for key, value in result}
