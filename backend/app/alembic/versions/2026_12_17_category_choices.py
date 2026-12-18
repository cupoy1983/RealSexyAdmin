"""Allow several distinct platform leaves per source category."""
from alembic import op
import sqlalchemy as sa

revision = "epcchoices01"
down_revision = "epccatalog01"
branch_labels = depends_on = None
table = "epc_platform_category_mapping"


def upgrade():
    op.create_unique_constraint("uk_epc_category_leaf", table, ["platform", "category_code", "leaf_id"])
    op.drop_constraint("uk_epc_platform_category", table, type_="unique")


def downgrade():
    op.create_unique_constraint("uk_epc_platform_category", table, ["platform", "category_code"])
    op.drop_constraint("uk_epc_category_leaf", table, type_="unique")
