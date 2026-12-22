"""保存 1688 采购退款回查结果。"""

import sqlalchemy as sa
from alembic import op

revision = "ficpurrefund01"
down_revision = "ficpaynotice01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("fic_purchase_order", sa.Column("refund_sync_issue", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.create_table(
        "fic_purchase_refund",
        sa.Column("refund_no", sa.String(72), primary_key=True),
        sa.Column("purchase_key", sa.String(72), sa.ForeignKey("fic_purchase_order.key", ondelete="RESTRICT"), nullable=False),
        sa.Column("platform_status", sa.String(64), nullable=False),
        sa.Column("entry_ids", sa.JSON(), nullable=False),
        sa.Column("applied_amount", sa.Numeric(18, 4)),
        sa.Column("applied_shipping", sa.Numeric(18, 4)),
        sa.Column("refunded_amount", sa.Numeric(18, 4)),
        sa.Column("refunded_shipping", sa.Numeric(18, 4)),
        sa.Column("status_updated_at", sa.DateTime()),
        sa.Column("synced_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_fic_purchase_refund_purchase_key", "fic_purchase_refund", ["purchase_key"])


def downgrade():
    op.drop_index("ix_fic_purchase_refund_purchase_key", table_name="fic_purchase_refund")
    op.drop_table("fic_purchase_refund")
    op.drop_column("fic_purchase_order", "refund_sync_issue")
