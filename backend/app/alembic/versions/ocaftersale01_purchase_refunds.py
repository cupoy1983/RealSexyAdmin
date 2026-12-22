"""销售退款申请依据及关联采购的售后处理记录。"""
import sqlalchemy as sa
from alembic import op

revision = "ocaftersale01"
down_revision = "ocdropshipcfg01"
branch_labels = None
depends_on = None

FIELDS = {
    "fic_refund": {"goods_status": sa.String(16), "requested_amount": sa.Numeric(18, 4)},
    "fic_refund_detail": {"requested_quantity": sa.Integer(), "requested_amount": sa.Numeric(18, 4)},
    "fic_purchase_order": {"aftersales": sa.JSON(), "aftersales_issue": sa.String(256),
                           "aftersales_notice": sa.String(256)},
}


def upgrade():
    for table, fields in FIELDS.items():
        for name, datatype in fields.items():
            op.add_column(table, sa.Column(name, datatype, nullable=True))


def downgrade():
    for table, fields in reversed(FIELDS.items()):
        for name in reversed(fields):
            op.drop_column(table, name)
