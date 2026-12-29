"""Persist product-library category reviews and exceptions."""

import sqlalchemy as sa
from alembic import op

revision = "epccatreview01"
down_revision = "ordselfaudit01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("epc_captured_product", sa.Column("category_revision", sa.Integer(), server_default=sa.text("0"), nullable=False))
    op.create_table(
        "epc_product_category_review",
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("epc_captured_product.id"), primary_key=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("review_complete", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("reason", sa.String(512), nullable=False),
        sa.Column("resolution", sa.String(240)),
        sa.CheckConstraint("state IN ('abnormal','reviewed')", name="ck_epc_product_category_review_state"),
    )
    op.create_index("ix_epc_product_category_review_state", "epc_product_category_review", ["state"])


def downgrade():
    op.drop_table("epc_product_category_review")
    op.drop_column("epc_captured_product", "category_revision")
