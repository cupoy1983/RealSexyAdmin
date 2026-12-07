"""独立保存 OA 采集产品与库内编码。"""

import sqlalchemy as sa
from alembic import op

revision = "capturepool01"
down_revision = "kmshorttitle01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "epc_captured_product",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source_id", sa.String(32), nullable=False, unique=True),
        sa.Column("source_url", sa.String(160), nullable=False),
        sa.Column("title", sa.String(256), nullable=False),
        sa.Column("category_code", sa.String(64), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(80), nullable=False, unique=True),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.UniqueConstraint("category_code", "sequence", name="uk_epc_capture_category_sequence"),
    )


def downgrade():
    op.drop_table("epc_captured_product")
