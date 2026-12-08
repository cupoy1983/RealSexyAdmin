"""Keep collected product codes reserved after library deletion."""

import sqlalchemy as sa
from alembic import op

revision = "capturelib01"
down_revision = "selrelease01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("epc_captured_product", sa.Column(
        "is_deleted", sa.Boolean(), nullable=False, server_default=sa.text("0"),
    ))


def downgrade():
    op.drop_column("epc_captured_product", "is_deleted")
