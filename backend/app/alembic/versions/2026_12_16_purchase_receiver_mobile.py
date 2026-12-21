"""保存已核实的 1688 采购收件手机号密文。"""

import sqlalchemy as sa
from alembic import op

revision = "ficpurmobile01"
down_revision = "ocgroupcmd01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("fic_purchase_order", sa.Column("receiver_mobile_encrypted", sa.String(255), nullable=True))


def downgrade():
    op.drop_column("fic_purchase_order", "receiver_mobile_encrypted")
