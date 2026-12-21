"""销售售后工单、明细与独立同步断点。"""

import sqlalchemy as sa
from alembic import op

revision = "ficrefundsync01"
down_revision = "ficorders01"
branch_labels = None
depends_on = None


def upgrade():
    identity = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
    op.create_table(
        "fic_refund",
        sa.Column("source_id", sa.String(64), primary_key=True),
        sa.Column("source_sid", sa.String(64)),
        sa.Column("shop_id", sa.String(64)),
        sa.Column("order_id", identity, sa.ForeignKey("fic_order.id", ondelete="RESTRICT")),
        sa.Column("platform_refund_id", sa.String(128)),
        sa.Column("platform_order_no", sa.String(128)),
        sa.Column("aftersale_type", sa.String(16), nullable=False),
        sa.Column("workorder_status", sa.String(32)),
        sa.Column("platform_status", sa.String(64)),
        sa.Column("system_refund_amount", sa.Numeric(18, 4)),
        sa.Column("platform_refund_amount", sa.Numeric(18, 4)),
        sa.Column("applied_at", sa.DateTime),
        sa.Column("completed_at", sa.DateTime),
        sa.Column("source_updated_at", sa.DateTime, nullable=False),
        sa.Column("synced_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_fic_refund_source_sid", "fic_refund", ["source_sid"])
    op.create_table(
        "fic_refund_detail",
        sa.Column("refund_id", sa.String(64), sa.ForeignKey("fic_refund.source_id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("source_line_id", sa.String(64), primary_key=True),
        sa.Column("order_detail_id", identity, sa.ForeignKey("fic_order_detail.id", ondelete="RESTRICT")),
        sa.Column("platform_order_no", sa.String(128)),
        sa.Column("platform_item_id", sa.String(128)),
        sa.Column("platform_sku_id", sa.String(128)),
        sa.Column("system_refund_amount", sa.Numeric(18, 4)),
        sa.Column("platform_refund_amount", sa.Numeric(18, 4)),
    )
    op.create_table(
        "fic_sync_checkpoint",
        sa.Column("task", sa.String(32), primary_key=True),
        sa.Column("completed_through", sa.DateTime),
        sa.Column("review_target", sa.DateTime),
    )


def downgrade():
    op.drop_table("fic_sync_checkpoint")
    op.drop_table("fic_refund_detail")
    op.drop_table("fic_refund")
