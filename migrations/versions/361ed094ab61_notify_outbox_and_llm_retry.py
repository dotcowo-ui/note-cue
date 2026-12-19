"""notify outbox and llm retry

Revision ID: 361ed094ab61
Revises: d4a7e2c9f613
Create Date: 2026-12-18 16:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "361ed094ab61"
down_revision: str | Sequence[str] | None = "d4a7e2c9f613"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOG_TABLE = "notification_log"
MESSAGE_TABLE = "raw_message"
RESULT_PENDING = "sending"
RESULT_FAILED = "failed"
LEGACY_FAILED_KEY_INFIX = ":failed:"

log_table = sa.table(
    LOG_TABLE,
    sa.column("id", sa.Integer()),
    sa.column("dedup_key", sa.String()),
    sa.column("result", sa.String()),
    sa.column("gmt_create", sa.BigInteger()),
    sa.column("gmt_modified", sa.BigInteger()),
)


def upgrade() -> None:
    """Upgrade schema：推送记录改为「先占键再发送」（pending / 尝试次数 / 占用时刻），消息记录模型请求失败轮数。

    已有推送记录视为尝试过一次，gmt_modified 取 gmt_create。
    """
    with op.batch_alter_table(LOG_TABLE) as batch_op:
        batch_op.add_column(sa.Column("attempts", sa.Integer(), nullable=False, server_default="1"))
        batch_op.add_column(sa.Column("claimed_at", sa.BigInteger(), nullable=True))
        batch_op.add_column(sa.Column("gmt_modified", sa.BigInteger(), nullable=True))
    op.execute(log_table.update().values(gmt_modified=log_table.c.gmt_create))
    with op.batch_alter_table(LOG_TABLE) as batch_op:
        batch_op.alter_column("gmt_modified", existing_type=sa.BigInteger(), nullable=False)
    with op.batch_alter_table(MESSAGE_TABLE) as batch_op:
        batch_op.add_column(sa.Column("llm_request_failures", sa.Integer(), nullable=False, server_default="0"))
        batch_op.add_column(sa.Column("retry_after", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    """Downgrade schema：旧版本只要去重键存在就当作已发送。

    因此排队 / 发送中的记录删掉，失败记录的键改回旧格式 ``<键>:failed:<id>``，旧版本才会补发。
    """
    op.execute(log_table.delete().where(log_table.c.result == RESULT_PENDING))
    legacy_key = log_table.c.dedup_key + LEGACY_FAILED_KEY_INFIX + sa.cast(log_table.c.id, sa.String())
    op.execute(log_table.update().where(log_table.c.result == RESULT_FAILED).values(dedup_key=legacy_key))
    with op.batch_alter_table(MESSAGE_TABLE) as batch_op:
        batch_op.drop_column("retry_after")
        batch_op.drop_column("llm_request_failures")
    with op.batch_alter_table(LOG_TABLE) as batch_op:
        batch_op.drop_column("gmt_modified")
        batch_op.drop_column("claimed_at")
        batch_op.drop_column("attempts")
