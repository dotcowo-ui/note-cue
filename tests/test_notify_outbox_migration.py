"""推送占键 / 模型重试迁移：可升可降，已有数据按约定转换。"""

import asyncio
import sqlite3
from pathlib import Path

from alembic import command

from tests.test_notification_index_migration import NOW_MILLIS, _config, _seed

PREVIOUS_REVISION = "d4a7e2c9f613"
OUTBOX_REVISION = "361ed094ab61"
LATER_MILLIS = NOW_MILLIS + 1000


def _rows(path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    with sqlite3.connect(path) as connection:
        return connection.execute(sql, params).fetchall()


def _columns(path: Path, table: str) -> set[str]:
    return {row[1] for row in _rows(path, f"PRAGMA table_info('{table}')")}


def _seed_message(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO raw_message (group_id, message_id, sender_id, sender_name, sent_at, segments, plain_text,"
            " is_at_me, is_at_all, is_announcement, prefilter_result, is_processed, gmt_create, gmt_modified)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (900000001, "1", 700000001, "", NOW_MILLIS, "[]", "原文", 0, 0, 0, "direct", 0, NOW_MILLIS, NOW_MILLIS),
        )


async def test_outbox_migration_upgrade_and_downgrade(tmp_path: Path) -> None:
    path = tmp_path / "outbox.db"
    config = _config(f"sqlite+aiosqlite:///{path}")
    await asyncio.to_thread(command.upgrade, config, PREVIOUS_REVISION)
    _seed(path)
    _seed_message(path)

    await asyncio.to_thread(command.upgrade, config, OUTBOX_REVISION)
    assert {"attempts", "claimed_at", "gmt_modified"} <= _columns(path, "notification_log")
    assert {"llm_request_failures", "retry_after"} <= _columns(path, "raw_message")
    logs = _rows(path, "SELECT attempts, claimed_at, gmt_modified, gmt_create FROM notification_log")
    assert logs and all(row == (1, None, NOW_MILLIS, NOW_MILLIS) for row in logs)
    assert _rows(path, "SELECT llm_request_failures, retry_after FROM raw_message") == [(0, None)]

    # 新版本写下的数据：一条失败、一条排队中
    with sqlite3.connect(path) as connection:
        connection.executemany(
            "INSERT INTO notification_log (dedup_key, item_id, channel, kind, result, error, attempts, gmt_create,"
            " gmt_modified) VALUES (?, 1, 'bark', 'immediate', ?, '', ?, ?, ?)",
            [
                ("immediate:1:0:bark", "failed", 2, LATER_MILLIS, LATER_MILLIS),
                ("rescheduled:1:1:bark", "sending", 0, LATER_MILLIS, LATER_MILLIS),
            ],
        )
    await asyncio.to_thread(command.downgrade, config, PREVIOUS_REVISION)
    assert "attempts" not in _columns(path, "notification_log")
    assert "retry_after" not in _columns(path, "raw_message")
    sql = "SELECT dedup_key FROM notification_log WHERE gmt_create = ?"
    keys = [row[0] for row in _rows(path, sql, (LATER_MILLIS,))]
    # 旧版本只要键存在就当作已发送：排队的删掉，失败的改回旧格式，旧版本才会补发
    assert len(keys) == 1 and keys[0].startswith("immediate:1:0:bark:failed:")

    await asyncio.to_thread(command.upgrade, config, OUTBOX_REVISION)
    assert "claimed_at" in _columns(path, "notification_log")
