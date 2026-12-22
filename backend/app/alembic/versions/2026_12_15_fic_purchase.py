"""新增关联代发采购记录和采购明细。"""

import sqlalchemy as sa
from alembic import op

revision = "ficpurchase01"
down_revision = "ficrefundsync01"
branch_labels = None
depends_on = None


def upgrade():
    identity = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
    op.add_column("fic_order", sa.Column("purchase_checked_at", sa.DateTime()))
    op.create_index("ix_fic_order_purchase_checked_at", "fic_order", ["purchase_checked_at"])
    op.add_column("fic_order_detail", sa.Column("km_purchase_code", sa.String(64)))
    op.create_index("ix_fic_order_detail_km_purchase_code", "fic_order_detail", ["km_purchase_code"])
    op.create_table(
        "fic_purchase_order",
        sa.Column("key", sa.String(72), primary_key=True),
        sa.Column("order_id", identity, sa.ForeignKey("fic_order.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("km_purchase_code", sa.String(64), unique=True),
        sa.Column("km_purchase_id", sa.String(64), unique=True),
        sa.Column("buyer_order_no", sa.String(64), unique=True),
        sa.Column("method", sa.String(16)),
        sa.Column("erp_status", sa.String(32)),
        sa.Column("trade_status", sa.String(32)),
        sa.Column("booked_amount", sa.Numeric(18, 4)),
        sa.Column("goods_paid", sa.Numeric(18, 4)),
        sa.Column("shipping_paid", sa.Numeric(18, 4)),
        sa.Column("total_paid", sa.Numeric(18, 4)),
        sa.Column("paid_at", sa.DateTime),
        sa.Column("synced_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_fic_purchase_order_order_id", "fic_purchase_order", ["order_id"])
    op.create_table(
        "fic_purchase_order_detail",
        sa.Column("purchase_key", sa.String(72), sa.ForeignKey("fic_purchase_order.key", ondelete="RESTRICT"), primary_key=True),
        sa.Column("line_key", sa.String(160), primary_key=True),
        sa.Column("sale_detail_id", identity, sa.ForeignKey("fic_order_detail.id", ondelete="RESTRICT")),
        sa.Column("sku_code", sa.String(100)),
        sa.Column("quantity", sa.Numeric(18, 4), nullable=False),
        sa.Column("booked_amount", sa.Numeric(18, 4)),
        sa.Column("tracking_no", sa.String(128)),
        sa.Column("logistics_company", sa.String(128)),
    )


def downgrade():
    op.drop_table("fic_purchase_order_detail")
    op.drop_table("fic_purchase_order")
    op.drop_index("ix_fic_order_detail_km_purchase_code", table_name="fic_order_detail")
    op.drop_column("fic_order_detail", "km_purchase_code")
    op.drop_index("ix_fic_order_purchase_checked_at", table_name="fic_order")
    op.drop_column("fic_order", "purchase_checked_at")
