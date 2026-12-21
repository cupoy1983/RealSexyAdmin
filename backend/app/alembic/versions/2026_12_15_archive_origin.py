"""保留商品档案的本地建档来源。"""

import sqlalchemy as sa
from alembic import op

revision = "epcarchiveorigin01"
down_revision = "ficpurcancel01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("epc_item", sa.Column("archive_origin", sa.String(16), comment="本地建档来源"))


def downgrade():
    op.drop_column("epc_item", "archive_origin")
