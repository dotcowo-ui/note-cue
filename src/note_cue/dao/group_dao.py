"""group_info 表数据访问。"""

from collections.abc import Collection

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import GroupInfo


@wrap_dao_errors
async def get_group(session: AsyncSession, group_id: int) -> GroupInfo | None:
    """按群号查询。"""
    return await session.get(GroupInfo, group_id)


@wrap_dao_errors
async def list_groups(session: AsyncSession) -> list[GroupInfo]:
    """列出全部群，按群号排序。"""
    result = await session.scalars(select(GroupInfo).order_by(GroupInfo.group_id))
    return list(result)


@wrap_dao_errors
async def get_group_names(session: AsyncSession) -> dict[int, str]:
    """群号到群名的映射。"""
    rows = await session.execute(select(GroupInfo.group_id, GroupInfo.name))
    return {group_id: name for group_id, name in rows}


@wrap_dao_errors
async def get_group_labels(session: AsyncSession) -> dict[int, str]:
    """群号到显示名的映射：自己写的备注优先，其次群名；两者都空的群不在内。"""
    rows = await session.execute(select(GroupInfo.group_id, GroupInfo.note, GroupInfo.name))
    return {group_id: note or name for group_id, note, name in rows if note or name}


@wrap_dao_errors
async def list_existing_ids(session: AsyncSession, group_ids: Collection[int]) -> set[int]:
    """给定群号中库里确实存在的那些（``IN`` 参数绑定）。"""
    if not group_ids:
        return set()
    result = await session.scalars(select(GroupInfo.group_id).where(GroupInfo.group_id.in_(group_ids)))
    return set(result)


@wrap_dao_errors
async def update_tiers(session: AsyncSession, group_ids: Collection[int], tier: str, modified_at: int) -> int:
    """把一批群设为同一分级，返回实际更新的行数。不提交，事务由调用方控制。"""
    if not group_ids:
        return 0
    statement = (
        update(GroupInfo)
        .where(GroupInfo.group_id.in_(group_ids))
        .values(tier=tier, gmt_modified=modified_at)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return result.rowcount
