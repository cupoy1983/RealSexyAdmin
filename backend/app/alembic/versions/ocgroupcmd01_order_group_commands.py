"""订单群指令去重和运行监控。"""

import sqlalchemy as sa
from alembic import op

revision = "ocgroupcmd01"
down_revision = "ocaftersale01"
branch_labels = None
depends_on = None

FIELDS = {"business_group": sa.String(256),
          "overdue_minutes": sa.Integer(), "sync_health": sa.JSON()}


def upgrade():
    for name, kind in FIELDS.items():
        op.add_column("oc_config", sa.Column(name, kind, nullable=True))
    op.create_table(
        "oc_group_command",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("channel", sa.String(64), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("sid", sa.String(64), nullable=False),
        sa.Column("action", sa.String(24), nullable=False),
        sa.Column("buyer_no", sa.String(64)),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.Column("processed_at", sa.DateTime()),
        sa.Column("result", sa.String(256)),
        sa.Column("replied_at", sa.DateTime()),
        sa.Column("attempts", sa.Integer(), nullable=False),
    )
    op.create_index("ix_oc_group_command_sid", "oc_group_command", ["sid"])
    op.create_index("ix_oc_group_command_pending", "oc_group_command", ["replied_at", "received_at"])


def downgrade():
    op.drop_table("oc_group_command")
    for name in reversed(FIELDS):
        op.drop_column("oc_config", name)
