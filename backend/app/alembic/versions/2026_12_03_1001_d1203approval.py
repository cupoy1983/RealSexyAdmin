"""新增钉钉审批台账。"""

import sqlalchemy as sa
from alembic import op

revision = "d1203approval"
down_revision = "d1203ecmerge"
branch_labels = None
depends_on = None

TABLE = "ecommerce_dingtalk_approval"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("instance_id", sa.String(128), nullable=False),
        sa.Column("template_name", sa.String(64), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("accounting_month", sa.String(7), nullable=True),
        sa.Column("form", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("instance_id"),
    )
    op.create_index("ix_ecommerce_dingtalk_approval_accounting_month", TABLE, ["accounting_month"])


def downgrade() -> None:
    op.drop_table(TABLE)
