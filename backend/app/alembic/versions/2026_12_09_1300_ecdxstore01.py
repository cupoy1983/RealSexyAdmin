"""Add the Dianxiaomi claim flag to ecommerce stores."""

import sqlalchemy as sa
from alembic import op

revision = "ecdxstore01"
down_revision = "ecprofitmerge01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "ecommerce_store",
        sa.Column("dianxiaomi_enabled", sa.Boolean(), nullable=False, server_default=sa.false(),
                  comment="允许店小秘采集认领"),
    )


def downgrade() -> None:
    op.drop_column("ecommerce_store", "dianxiaomi_enabled")
