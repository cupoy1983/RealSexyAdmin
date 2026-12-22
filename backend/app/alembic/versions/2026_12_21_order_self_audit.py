"""独立审单设置以及按销售主单保存的审核结果。"""
from alembic import op
import sqlalchemy as sa

revision = "ordselfaudit01"
down_revision = "ordcatmerge01"
branch_labels = None
depends_on = None


def _add(table, column):
    if op.get_context().as_sql or column.name not in {
        c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)
    }:
        op.add_column(table, column)


def upgrade():
    _add("ecommerce_store", sa.Column("audit_enabled", sa.Boolean(), server_default=sa.false(), nullable=False))
    _add("oc_config", sa.Column("audit_config", sa.JSON(), nullable=True))
    _add("oc_source_order", sa.Column("audit_result", sa.JSON(), nullable=True))
    _add("oc_source_order", sa.Column("audit_checked_at", sa.DateTime(), nullable=True))


def downgrade():
    op.drop_column("ecommerce_store", "audit_enabled")
    op.drop_column("oc_source_order", "audit_checked_at")
    op.drop_column("oc_source_order", "audit_result")
    op.drop_column("oc_config", "audit_config")
