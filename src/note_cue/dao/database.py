"""数据库引擎与会话工厂。"""

import logging
from pathlib import Path
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

SQLITE_BACKEND = "sqlite"
IN_MEMORY_DATABASE = ":memory:"
SQLITE_BUSY_TIMEOUT_MILLIS = 30_000
"""拿不到写锁时等待的毫秒数；sqlite3 默认只等 5 秒，补漏与实时消息并发写库时不够。"""
SQLITE_JOURNAL_MODE_WAL = "wal"
DRIVER_LOGGER_NAME = "aiosqlite"
"""aiosqlite 在 DEBUG 级别会把每条语句连同参数（消息原文、QQ 号、昵称）打进日志。"""

SessionFactory = async_sessionmaker[AsyncSession]


def _configure_sqlite_connection(dbapi_connection: Any, _record: Any) -> None:
    """每个新连接：开外键约束、设写锁等待时间、切到 WAL。

    WAL 让读不再阻塞写、写也不阻塞读；它记在数据库文件里，已有的库第一次连上时自动切换，
    内存库不支持 WAL，PRAGMA 会保持 memory 模式而不报错。
    """
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MILLIS:d}")
    cursor.execute(f"PRAGMA journal_mode={SQLITE_JOURNAL_MODE_WAL}")
    cursor.close()


def create_engine(database_url: str) -> AsyncEngine:
    """创建异步引擎；SQLite 会自动创建数据库所在目录，并开启外键约束、写锁等待与 WAL。

    报错时不在异常与日志里带 SQL 参数（``hide_parameters``）：参数里有消息原文、QQ 号与昵称。

    Args:
        database_url: 如 ``sqlite+aiosqlite:///data/note_cue.db``。
    """
    url = make_url(database_url)
    if url.get_backend_name() == SQLITE_BACKEND and url.database and url.database != IN_MEMORY_DATABASE:
        Path(url.database).parent.mkdir(parents=True, exist_ok=True)
    # 即使应用开了 DEBUG，驱动日志也只放行 WARNING 以上，避免绕过 hide_parameters 泄露参数
    logging.getLogger(DRIVER_LOGGER_NAME).setLevel(logging.WARNING)
    engine = create_async_engine(database_url, hide_parameters=True)
    if url.get_backend_name() == SQLITE_BACKEND:
        event.listen(engine.sync_engine, "connect", _configure_sqlite_connection)
    return engine


def create_session_factory(engine: AsyncEngine) -> SessionFactory:
    """创建会话工厂；提交后对象不过期，便于在会话外读取已加载字段。"""
    return async_sessionmaker(engine, expire_on_commit=False)
