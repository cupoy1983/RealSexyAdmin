"""保留快麦采购单返回的外部编号和来源平台单号。"""

import sqlalchemy as sa
from alembic import op

revision = "ficpursource01"
down_revision = "epcarchiveorigin01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("fic_purchase_order", sa.Column("km_external_code", sa.String(128)))
    op.add_column("fic_purchase_order", sa.Column("source_platform_order_no", sa.String(128)))
    op.create_index("ix_fic_purchase_order_km_external_code", "fic_purchase_order", ["km_external_code"])


def downgrade():
    op.drop_index("ix_fic_purchase_order_km_external_code", table_name="fic_purchase_order")
    op.drop_column("fic_purchase_order", "source_platform_order_no")
    op.drop_column("fic_purchase_order", "km_external_code")
