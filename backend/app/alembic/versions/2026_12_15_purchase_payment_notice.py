"""保留待付款金额与付款提醒进度。"""

import sqlalchemy as sa
from alembic import op

revision = "ficpaynotice01"
down_revision = "ficpurchase01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("fic_purchase_order", sa.Column("payable_amount", sa.Numeric(18, 4)))
    op.add_column("fic_purchase_order", sa.Column("payable_shipping", sa.Numeric(18, 4)))
    op.add_column("fic_purchase_order", sa.Column("unpaid_since_at", sa.DateTime()))
    op.add_column("fic_purchase_order", sa.Column("payment_notice_at", sa.DateTime()))
    op.add_column("fic_purchase_order", sa.Column("payment_overdue_notice_at", sa.DateTime()))


def downgrade():
    for name in ("payment_overdue_notice_at", "payment_notice_at", "unpaid_since_at", "payable_shipping", "payable_amount"):
        op.drop_column("fic_purchase_order", name)
