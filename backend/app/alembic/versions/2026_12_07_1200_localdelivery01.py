"""本地规格发货方式，不依赖快麦副本生命周期。"""
import sqlalchemy as sa
from alembic import op

revision = "localdelivery01"
down_revision = "a1688mirror02"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("epc_sku_delivery",
        sa.Column("sku_key", sa.String(160), primary_key=True),
        sa.Column("sku_outer_id", sa.String(64), nullable=False),
        sa.Column("delivery_mode", sa.String(12), nullable=False),
        sa.Column("updated_by", sa.Integer(), nullable=False),
    )
    op.create_index("ix_epc_sku_delivery_sku_outer_id", "epc_sku_delivery", ["sku_outer_id"])


def downgrade():
    op.drop_table("epc_sku_delivery")
