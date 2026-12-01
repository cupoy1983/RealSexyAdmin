"""1688 映射本地副本与同步状态。"""

import sqlalchemy as sa
from alembic import op

revision = "a1688mirror02"
down_revision = "a1688source01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "epc_1688_mapping",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("sys_item_id", sa.String(32), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=False),
    )
    op.create_index("ix_epc_1688_mapping_product_id", "epc_1688_mapping", ["product_id"])
    op.create_index("ix_epc_1688_mapping_sys_item_id", "epc_1688_mapping", ["sys_item_id"])
    op.create_table(
        "epc_1688_mapping_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("last_success_at", sa.DateTime(), nullable=True),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.String(512), nullable=False),
    )


def downgrade():
    op.drop_table("epc_1688_mapping_state")
    op.drop_table("epc_1688_mapping")
