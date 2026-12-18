"""sync_cursor 表数据访问。"""

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import SyncCursor


@wrap_dao_errors
async def get_cursor(session: AsyncSession, group_id: int) -> SyncCursor | None:
    """查询某个群的同步进度。"""
    return await session.get(SyncCursor, group_id)


@wrap_dao_errors
async def save_cursor(session: AsyncSession, cursor: SyncCursor) -> None:
    """新增或更新同步进度（调用方负责提交）。"""
    await session.merge(cursor)


@wrap_dao_errors
async def get_last_message_seq(session: AsyncSession, group_id: int) -> int:
    """某个群已同步到的最大消息序号；没有记录时为 0。"""
    cursor = await session.get(SyncCursor, group_id)
    return cursor.last_message_seq if cursor is not None else 0
