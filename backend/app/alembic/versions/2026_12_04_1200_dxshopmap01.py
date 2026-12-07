"""店小秘与系统店铺的映射。"""

import sqlalchemy as sa
from alembic import op

revision = "dxshopmap01"
down_revision = "a1688mirror02"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "epc_dianxiaomi_shop_mapping",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("system_store_id", sa.Integer(), nullable=False),
        sa.Column("account_key", sa.String(32), nullable=False),
        sa.Column("platform", sa.String(32), nullable=False),
        sa.Column("target_shop_name", sa.String(128), nullable=False),
        sa.Column("draft_shop_name", sa.String(128), nullable=True),
        sa.UniqueConstraint("account_key", "system_store_id", name="uk_dx_account_store"),
        sa.UniqueConstraint("account_key", "platform", "target_shop_name", name="uk_dx_account_target"),
    )


def downgrade():
    op.drop_table("epc_dianxiaomi_shop_mapping")
