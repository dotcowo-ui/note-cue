"""maintenance job

Revision ID: e5b1c7a3d902
Revises: 361ed094ab61
Create Date: 2026-12-20 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e5b1c7a3d902"
down_revision: str | Sequence[str] | None = "361ed094ab61"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JOB_TABLE = "maintenance_job"
QUEUE_TABLE = "maintenance_queue"
SHORT_STRING_LENGTH = 32


def upgrade() -> None:
    """Upgrade schema：看板「维护」任务表与重新整理的待重判消息队列。"""
    op.create_table(
        JOB_TABLE,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("kind", sa.String(length=SHORT_STRING_LENGTH), nullable=False),
        sa.Column("status", sa.String(length=SHORT_STRING_LENGTH), nullable=False),
        sa.Column("pause_reason", sa.String(length=SHORT_STRING_LENGTH), nullable=False),
        sa.Column("total_messages", sa.Integer(), nullable=False),
        sa.Column("done_messages", sa.Integer(), nullable=False),
        sa.Column("deleted_items", sa.Integer(), nullable=False),
        sa.Column("kept_items", sa.Integer(), nullable=False),
        sa.Column("unrejudgeable_items", sa.Integer(), nullable=False),
        sa.Column("created_items", sa.Integer(), nullable=False),
        sa.Column("merged_items", sa.Integer(), nullable=False),
        sa.Column("archived_items", sa.Integer(), nullable=False),
        sa.Column("llm_candidates", sa.Integer(), nullable=False),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.Column("finished_at", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_maintenance_job_kind_status", JOB_TABLE, ["kind", "status"], unique=False)
    op.create_table(
        QUEUE_TABLE,
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("raw_message_id", sa.Integer(), nullable=False),
        sa.Column("sent_at", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["job_id"], [f"{JOB_TABLE}.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["raw_message_id"], ["raw_message.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("job_id", "raw_message_id"),
    )
    op.create_index("idx_maintenance_queue_job_sent", QUEUE_TABLE, ["job_id", "sent_at"], unique=False)


def downgrade() -> None:
    """Downgrade schema。"""
    op.drop_index("idx_maintenance_queue_job_sent", table_name=QUEUE_TABLE)
    op.drop_table(QUEUE_TABLE)
    op.drop_index("idx_maintenance_job_kind_status", table_name=JOB_TABLE)
    op.drop_table(JOB_TABLE)
