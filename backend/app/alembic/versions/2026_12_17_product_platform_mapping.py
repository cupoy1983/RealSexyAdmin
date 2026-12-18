"""商品中心平台类目及变种主题映射。"""
from alembic import op
import sqlalchemy as sa

revision = "epccatmap01"
down_revision = "epcidentity01"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "epc_platform_category_mapping",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("category_code", sa.String(64), nullable=False),
        sa.Column("platform", sa.String(32), nullable=False),
        sa.Column("path", sa.String(512), nullable=False),
        sa.Column("leaf_id", sa.String(64), nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False),
        sa.UniqueConstraint("platform", "category_code", name="uk_epc_platform_category"),
    )
    op.create_table(
        "epc_platform_variant_mapping",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("mapping_id", sa.Integer, sa.ForeignKey("epc_platform_category_mapping.id"), nullable=False),
        sa.Column("source", sa.String(64), nullable=False),
        sa.Column("target", sa.String(64), nullable=False),
        sa.UniqueConstraint("mapping_id", "source", name="uk_epc_variant_topic"),
    )


def downgrade():
    op.drop_table("epc_platform_variant_mapping")
    op.drop_table("epc_platform_category_mapping")
