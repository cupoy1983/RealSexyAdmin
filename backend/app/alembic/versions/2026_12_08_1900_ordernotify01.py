"""暂停异常通知去重状态与人工重试版本。"""
import sqlalchemy as sa
from alembic import op

revision = "ordernotify01"
down_revision = "orderhistory01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("oc_source_order", sa.Column("retry_version", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("oc_source_order", sa.Column("notification", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("oc_source_order", "notification")
    op.drop_column("oc_source_order", "retry_version")
