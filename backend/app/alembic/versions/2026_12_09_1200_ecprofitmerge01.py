"""Merge the ecommerce profit and current master migration branches."""

revision = "ecprofitmerge01"
down_revision = ("ac31ece7bb1d", "capturelib01")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
