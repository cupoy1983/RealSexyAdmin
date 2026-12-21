"""保存未付款采购取消的去重意图和回查状态。"""

import sqlalchemy as sa
from alembic import op

revision = "ficpurcancel01"
down_revision = "ficpurrefund01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("fic_purchase_order", sa.Column("cancel_state", sa.String(24)))
    op.add_column("fic_purchase_order", sa.Column("cancel_sales_refund_id", sa.String(64)))
    op.add_column("fic_purchase_order", sa.Column("cancel_requested_at", sa.DateTime()))
    op.add_column("fic_purchase_order", sa.Column("cancel_notice_at", sa.DateTime()))
    op.create_foreign_key(
        "fk_fic_purchase_cancel_sales_refund", "fic_purchase_order", "fic_refund",
        ["cancel_sales_refund_id"], ["source_id"], ondelete="RESTRICT",
    )


def downgrade():
    op.drop_constraint("fk_fic_purchase_cancel_sales_refund", "fic_purchase_order", type_="foreignkey")
    op.drop_column("fic_purchase_order", "cancel_notice_at")
    op.drop_column("fic_purchase_order", "cancel_requested_at")
    op.drop_column("fic_purchase_order", "cancel_sales_refund_id")
    op.drop_column("fic_purchase_order", "cancel_state")
