"""销售收件电话、采购来源及明文访问审计。"""

import sqlalchemy as sa
from alembic import op

revision = "ficmobilelog01"
down_revision = "ficpurmobile01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("fic_order", sa.Column("receiver_mobile_encrypted", sa.String(255)))
    op.add_column("fic_order", sa.Column("receiver_mobile_source", sa.String(16)))
    op.add_column("fic_purchase_order", sa.Column("receiver_mobile_source", sa.String(16)))
    for name in ("mobile_conflict", "mobile_notice_pending"):
        op.add_column("fic_purchase_order", sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "fic_mobile_access",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("sid", sa.String(64), nullable=False),
        sa.Column("purchase_key", sa.String(72)),
        sa.Column("action", sa.String(8), nullable=False),
        sa.Column("accessed_at", sa.DateTime(), nullable=False),
    )
    op.execute("UPDATE fic_purchase_order SET receiver_mobile_source = '1688' WHERE receiver_mobile_encrypted IS NOT NULL")
    # 仅补齐唯一一张已有交易号且已保存号码的采购，避免从多次采购历史猜测。
    op.execute("""
        UPDATE fic_order SET receiver_mobile_encrypted = (
            SELECT MAX(p.receiver_mobile_encrypted) FROM fic_purchase_order p
            WHERE p.order_id = fic_order.id AND p.buyer_order_no IS NOT NULL
        ), receiver_mobile_source = '1688'
        WHERE receiver_mobile_encrypted IS NULL AND id IN (
            SELECT order_id FROM fic_purchase_order WHERE buyer_order_no IS NOT NULL
            GROUP BY order_id HAVING COUNT(*) = 1 AND COUNT(receiver_mobile_encrypted) = 1
        )
    """)


def downgrade():
    op.drop_table("fic_mobile_access")
    for name in ("mobile_notice_pending", "mobile_conflict", "receiver_mobile_source"):
        op.drop_column("fic_purchase_order", name)
    op.drop_column("fic_order", "receiver_mobile_source")
    op.drop_column("fic_order", "receiver_mobile_encrypted")
