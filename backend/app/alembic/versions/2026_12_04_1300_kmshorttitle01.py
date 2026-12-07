"""保留已核实的快麦简称，避免订单导入覆盖。"""

import sqlalchemy as sa
from alembic import op

revision = "kmshorttitle01"
down_revision = "dxshopmap01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("ecommerce_store", sa.Column("kuaimai_short_title", sa.String(128), nullable=True, comment="已核实的快麦店铺简称"))


def downgrade():
    op.drop_column("ecommerce_store", "kuaimai_short_title")
