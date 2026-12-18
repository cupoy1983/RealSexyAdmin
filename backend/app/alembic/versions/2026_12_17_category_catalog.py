"""按平台保存已校验的类目树快照。"""
from alembic import op
import sqlalchemy as sa

revision = "epccatalog01"
down_revision = "epccatonly01"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "epc_platform_category_catalog",
        sa.Column("platform", sa.String(32), primary_key=True),
        sa.Column("sync_key", sa.String(32), nullable=False),
        sa.Column("nodes", sa.JSON, nullable=False),
    )


def downgrade():
    op.drop_table("epc_platform_category_catalog")
