"""1688 来源及映射定位标识。"""
import sqlalchemy as sa
from alembic import op

revision = "a1688source01"
down_revision = "e13097878b41"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("epc_1688_source",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("source_url", sa.String(160), nullable=False),
        sa.Column("sys_item_id", sa.BigInteger(), nullable=False),
        sa.Column("outer_id", sa.String(64), nullable=False),
        sa.Column("sku_links", sa.JSON(), nullable=False),
        sa.Column("mapping_state", sa.String(32), nullable=False),
        sa.Column("mapping_message", sa.String(512), nullable=False),
        sa.UniqueConstraint("product_id", "sys_item_id", name="uk_epc_source_product_item"))
    op.create_index("ix_epc_1688_source_product_id", "epc_1688_source", ["product_id"])


def downgrade():
    op.drop_table("epc_1688_source")
