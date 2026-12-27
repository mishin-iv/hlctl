"""Ad blocking per person"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "person", sa.Column("ad_block", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.add_column("person", sa.Column("ad_block_changed_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("person", "ad_block_changed_at")
    op.drop_column("person", "ad_block")
