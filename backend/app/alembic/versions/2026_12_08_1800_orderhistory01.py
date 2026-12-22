"""订单采购意图唯一约束与人工恢复留痕。"""
import sqlalchemy as sa
from alembic import op

revision = "orderhistory01"
down_revision = "ordercheck01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("oc_purchase_attempt",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("sid", sa.String(64), sa.ForeignKey("oc_source_order.sid"), nullable=False),
        sa.Column("active_sid", sa.String(64), nullable=True),
        sa.Column("out_order_id", sa.String(64), nullable=False),
        sa.Column("platform_order_id", sa.String(64), nullable=True),
        sa.Column("method", sa.String(16), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("active_sid"), sa.UniqueConstraint("platform_order_id"))
    op.create_index("ix_oc_purchase_attempt_sid", "oc_purchase_attempt", ["sid"])
    op.create_table("oc_order_action",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("sid", sa.String(64), sa.ForeignKey("oc_source_order.sid"), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("previous_state", sa.String(24), nullable=False),
        sa.Column("next_state", sa.String(24), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False))
    op.create_index("ix_oc_order_action_sid", "oc_order_action", ["sid"])


def downgrade():
    op.drop_table("oc_order_action")
    op.drop_table("oc_purchase_attempt")
