"""移除变种主题配置，保留平台分类。"""
from alembic import op
import sqlalchemy as sa

revision = "epccatonly01"
down_revision = "epccatmap01"
branch_labels = depends_on = None


def upgrade():
    op.drop_table("epc_platform_variant_mapping")


def downgrade():
    op.create_table(
        "epc_platform_variant_mapping",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("mapping_id", sa.Integer, sa.ForeignKey("epc_platform_category_mapping.id"), nullable=False),
        sa.Column("source", sa.String(64), nullable=False),
        sa.Column("target", sa.String(64), nullable=False),
        sa.UniqueConstraint("mapping_id", "source", name="uk_epc_variant_topic"),
    )
