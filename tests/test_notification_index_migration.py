"""P-3：notification_log.item_id 索引迁移可升可降，且不动已有数据。"""

import asyncio
import sqlite3
from pathlib import Path

from alembic import command
from alembic.config import Config

PROJECT_ROOT = Path(__file__).parent.parent
PREVIOUS_REVISION = "b2c8d5f1a934"
INDEX_REVISION = "d4a7e2c9f613"
ITEM_INDEX = "idx_notification_log_item"
LOG_ROWS = 3
NOW_MILLIS = 1_766_000_000_000


def _config(url: str) -> Config:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_url"] = url
    config.attributes["configure_logger"] = False
    return config


def _indexes(path: Path) -> set[str]:
    with sqlite3.connect(path) as connection:
        rows = connection.execute("PRAGMA index_list('notification_log')").fetchall()
    return {row[1] for row in rows}


def _log_count(path: Path) -> int:
    with sqlite3.connect(path) as connection:
        return connection.execute("SELECT COUNT(*) FROM notification_log").fetchone()[0]


def _seed(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO notice_item (title, summary, category, reason, is_relevant, is_direct, confidence, urgency,"
            " status, fingerprint, source_text, group_id, reschedule_count, gmt_create, gmt_modified)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "班会",
                "",
                "meeting",
                "",
                1,
                0,
                0.9,
                "digest",
                "pending",
                "fp",
                "原文",
                900000001,
                0,
                NOW_MILLIS,
                NOW_MILLIS,
            ),
        )
        connection.executemany(
            "INSERT INTO notification_log (dedup_key, item_id, channel, kind, result, error, gmt_create)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(f"key-{index}", 1, "email", "immediate", "sent", "", NOW_MILLIS) for index in range(LOG_ROWS)],
        )


async def test_item_index_upgrade_and_downgrade_keep_rows(tmp_path: Path) -> None:
    path = tmp_path / "index.db"
    config = _config(f"sqlite+aiosqlite:///{path}")
    await asyncio.to_thread(command.upgrade, config, PREVIOUS_REVISION)
    _seed(path)
    assert ITEM_INDEX not in _indexes(path)

    await asyncio.to_thread(command.upgrade, config, INDEX_REVISION)
    assert ITEM_INDEX in _indexes(path)
    assert _log_count(path) == LOG_ROWS
    with sqlite3.connect(path) as connection:
        plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM notification_log WHERE item_id = ?", (1,)
        ).fetchall()
    assert any(ITEM_INDEX in row[-1] for row in plan)

    await asyncio.to_thread(command.downgrade, config, PREVIOUS_REVISION)
    assert ITEM_INDEX not in _indexes(path)
    assert _log_count(path) == LOG_ROWS

    await asyncio.to_thread(command.upgrade, config, INDEX_REVISION)
    assert ITEM_INDEX in _indexes(path)
    assert _log_count(path) == LOG_ROWS
