"""订单中心开关与来源订单，不修改既有订单数据。"""
import sqlalchemy as sa
from alembic import op

revision = "orderbase01"
down_revision = "localdelivery01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("ecommerce_store", sa.Column("dropship_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
    config = op.create_table("oc_config",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("auto_purchase_enabled", sa.Boolean(), nullable=False),
        sa.Column("payment_start", sa.DateTime(), nullable=True),
        sa.Column("sync_cursor", sa.DateTime(), nullable=True),
        sa.Column("synced_at", sa.DateTime(), nullable=True),
        sa.Column("last_count", sa.Integer(), nullable=False),
    )
    op.bulk_insert(config, [{"id": 1, "auto_purchase_enabled": False, "last_count": 0}])
    op.create_table("oc_source_order",
        sa.Column("sid", sa.String(64), primary_key=True),
        sa.Column("shop_id", sa.String(64), nullable=False),
        sa.Column("paid_at", sa.DateTime(), nullable=True),
        sa.Column("source_status", sa.String(48), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("reason", sa.String(256), nullable=False),
        sa.Column("address", sa.JSON(), nullable=False),
        sa.Column("lines", sa.JSON(), nullable=False),
        sa.Column("synced_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_oc_source_order_shop_id", "oc_source_order", ["shop_id"])
    op.create_index("ix_oc_source_order_state", "oc_source_order", ["state"])


def downgrade():
    op.drop_table("oc_source_order")
    op.drop_table("oc_config")
    op.drop_column("ecommerce_store", "dropship_enabled")
