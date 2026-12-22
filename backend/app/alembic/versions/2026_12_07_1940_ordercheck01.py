"""来源状态完整性与只读采购校验结果。"""
import sqlalchemy as sa
from alembic import op

revision = "ordercheck01"
down_revision = "ordermerge01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("oc_source_order", sa.Column("source_flags", sa.JSON(), nullable=True))
    op.add_column("oc_source_order", sa.Column("validation", sa.JSON(), nullable=True))
    op.add_column("oc_source_order", sa.Column("checked_at", sa.DateTime(), nullable=True))


def downgrade():
    op.drop_column("oc_source_order", "checked_at")
    op.drop_column("oc_source_order", "validation")
    op.drop_column("oc_source_order", "source_flags")
