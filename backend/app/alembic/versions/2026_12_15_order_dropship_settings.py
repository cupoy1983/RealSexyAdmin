"""代发配置与销售订单的供应商留言来源。"""

import sqlalchemy as sa
from alembic import op

revision = "ocdropshipcfg01"
down_revision = "ficpursource01"
branch_labels = None
depends_on = None


def upgrade():
    for name, kind in (
        ("purchase_window_start", sa.Time()), ("purchase_window_end", sa.Time()),
        ("cli_expires_at", sa.DateTime()), ("supplier_message", sa.Text()),
    ):
        op.add_column("oc_config", sa.Column(name, kind))
    for name in ("buyer_message", "dropship_memo"):
        op.add_column("fic_order", sa.Column(name, sa.Text()))


def downgrade():
    for name in ("dropship_memo", "buyer_message"):
        op.drop_column("fic_order", name)
    for name in ("supplier_message", "cli_expires_at", "purchase_window_end", "purchase_window_start"):
        op.drop_column("oc_config", name)
