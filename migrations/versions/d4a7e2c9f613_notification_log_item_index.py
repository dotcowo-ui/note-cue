"""notification log item index

Revision ID: d4a7e2c9f613
Revises: b2c8d5f1a934
Create Date: 2026-12-18 10:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4a7e2c9f613"
down_revision: str | Sequence[str] | None = "b2c8d5f1a934"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ITEM_INDEX = "idx_notification_log_item"
TABLE_NAME = "notification_log"


def upgrade() -> None:
    """Upgrade schema：详情页与分诊右栏按事务查推送记录，原来只能全表扫描。"""
    op.create_index(ITEM_INDEX, TABLE_NAME, ["item_id"])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(ITEM_INDEX, table_name=TABLE_NAME)
