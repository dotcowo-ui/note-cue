"""notice item previous times

Revision ID: b2c8d5f1a934
Revises: 9e4f3a1b7d25
Create Date: 2026-12-18 10:20:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b2c8d5f1a934"
down_revision: str | Sequence[str] | None = "9e4f3a1b7d25"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("notice_item") as batch_op:
        batch_op.add_column(sa.Column("previous_start_at", sa.BigInteger(), nullable=True))
        batch_op.add_column(sa.Column("previous_deadline_at", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("notice_item") as batch_op:
        batch_op.drop_column("previous_deadline_at")
        batch_op.drop_column("previous_start_at")
