"""Persist the automatic selection plan's earliest next dispatch time."""

import sqlalchemy as sa
from alembic import op

revision = "selbatchrest01"
down_revision = "seldispatch01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("selection_collection_plan", sa.Column("rest_until", sa.DateTime(), nullable=True))


def downgrade():
    op.drop_column("selection_collection_plan", "rest_until")
