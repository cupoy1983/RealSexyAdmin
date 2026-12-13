"""Track Armbian-initiated selections separately from legacy leases."""

import sqlalchemy as sa
from alembic import op

revision = "seldispatch01"
down_revision = "iacabsence01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("selection_research_run", sa.Column("dispatch_state", sa.String(24), nullable=True))
    op.add_column("selection_research_run", sa.Column("dispatch_generation", sa.Integer(), nullable=True))
    op.create_index("ix_selection_research_run_dispatch_state", "selection_research_run", ["dispatch_state"])


def downgrade():
    op.drop_index("ix_selection_research_run_dispatch_state", table_name="selection_research_run")
    op.drop_column("selection_research_run", "dispatch_generation")
    op.drop_column("selection_research_run", "dispatch_state")
