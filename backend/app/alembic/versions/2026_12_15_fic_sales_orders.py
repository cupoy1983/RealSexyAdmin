"""新增快麦销售主单与子单，保留既有订单数据。"""

import sqlalchemy as sa
from alembic import op

revision = "ficorders01"
down_revision = "orderidentitymerge01"
branch_labels = None
depends_on = None


def upgrade():
    identity = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
    op.create_table(
        "fic_order",
        sa.Column("id", identity, primary_key=True, nullable=False),
        sa.Column("sid", sa.String(64), nullable=False),
        sa.Column("shop_id", sa.String(64), nullable=False),
        sa.Column("platform", sa.String(64), nullable=True),
        sa.Column("platform_order_no", sa.String(128), nullable=True),
        sa.Column("platform_status", sa.String(64), nullable=True),
        sa.Column("erp_status", sa.String(64), nullable=True),
        sa.Column("refund_status", sa.String(64), nullable=True),
        sa.Column("dropship_status", sa.String(32), nullable=True),
        sa.Column("is_cancelled", sa.Boolean, nullable=True),
        sa.Column("warehouse_id", sa.String(64), nullable=True),
        sa.Column("tags", sa.JSON, nullable=True),
        sa.Column("tracking_no", sa.String(128), nullable=True),
        sa.Column("logistics_company", sa.String(128), nullable=True),
        sa.Column("masked_shipping", sa.JSON, nullable=True),
        sa.Column("currency", sa.String(8), nullable=True),
        sa.Column("paid_amount", sa.Numeric(18, 4), nullable=True),
        sa.Column("shipping_amount", sa.Numeric(18, 4), nullable=True),
        sa.Column("refund_amount", sa.Numeric(18, 4), nullable=True),
        sa.Column("ordered_at", sa.DateTime, nullable=True),
        sa.Column("paid_at", sa.DateTime, nullable=True),
        sa.Column("shipped_at", sa.DateTime, nullable=True),
        sa.Column("completed_at", sa.DateTime, nullable=True),
        sa.Column("source_updated_at", sa.DateTime, nullable=True),
        sa.Column("synced_at", sa.DateTime, nullable=False),
    )
    op.create_index("uq_fic_order_sid", "fic_order", ["sid"], unique=True)
    op.create_index("ix_fic_order_shop_paid", "fic_order", ["shop_id", "paid_at"])
    op.create_index("ix_fic_order_source_updated", "fic_order", ["source_updated_at"])
    op.create_index("ix_fic_order_platform_no", "fic_order", ["platform_order_no"])
    op.create_table(
        "fic_order_detail",
        sa.Column("id", identity, primary_key=True, nullable=False),
        sa.Column("order_id", identity, sa.ForeignKey("fic_order.id", name="fk_fic_order_detail_order", ondelete="RESTRICT"), nullable=False),
        sa.Column("source_detail_id", sa.String(64), nullable=False),
        sa.Column("belong_sid", sa.String(64), nullable=True),
        sa.Column("platform_order_no", sa.String(128), nullable=True),
        sa.Column("platform_detail_no", sa.String(128), nullable=True),
        sa.Column("platform_item_id", sa.String(128), nullable=True),
        sa.Column("platform_sku_id", sa.String(128), nullable=True),
        sa.Column("erp_item_id", sa.String(64), nullable=True),
        sa.Column("erp_sku_id", sa.String(64), nullable=True),
        sa.Column("product_code", sa.String(100), nullable=True),
        sa.Column("sku_code", sa.String(100), nullable=True),
        sa.Column("product_snapshot", sa.JSON, nullable=True),
        sa.Column("quantity", sa.Integer, nullable=False),
        sa.Column("paid_amount", sa.Numeric(18, 4), nullable=True),
        sa.Column("cost_amount", sa.Numeric(18, 4), nullable=True),
        sa.Column("refund_amount", sa.Numeric(18, 4), nullable=True),
        sa.Column("platform_status", sa.String(64), nullable=True),
        sa.Column("erp_status", sa.String(64), nullable=True),
        sa.Column("refund_status", sa.String(64), nullable=True),
        sa.Column("fulfillment_status", sa.String(64), nullable=True),
        sa.Column("paid_at", sa.DateTime, nullable=True),
        sa.Column("shipped_at", sa.DateTime, nullable=True),
        sa.Column("completed_at", sa.DateTime, nullable=True),
        sa.Column("source_updated_at", sa.DateTime, nullable=True),
    )
    op.create_index("ix_fic_order_detail_source", "fic_order_detail", ["order_id", "source_detail_id"])
    op.create_index("ix_fic_order_detail_platform_no", "fic_order_detail", ["platform_detail_no"])
    op.create_index("ix_fic_order_detail_sku_code", "fic_order_detail", ["sku_code"])


def downgrade():
    op.drop_table("fic_order_detail")
    op.drop_table("fic_order")
