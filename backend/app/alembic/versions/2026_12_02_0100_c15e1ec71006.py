"""商品库分层维护配置及有上限的补采状态。"""
import sqlalchemy as sa
from alembic import op

revision = "c15e1ec71006"
down_revision = "c15e1ec71005"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("selection_product_maintenance_policy",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("category_ids", sa.JSON(), nullable=False),
        sa.Column("focus_hours", sa.Integer(), nullable=False),
        sa.Column("candidate_hours", sa.Integer(), nullable=False),
        sa.Column("ordinary_hours", sa.Integer(), nullable=False),
        sa.Column("max_retries", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("owner_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False))
    for column in [
        sa.Column("tier", sa.String(16), nullable=False, server_default="focus"),
        sa.Column("managed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_attempt_at", sa.DateTime(), nullable=True),
        sa.Column("last_success_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(256), nullable=True),
    ]:
        op.add_column("selection_product_watch", column)


def downgrade():
    connection = op.get_bind()
    policy = sa.table("selection_product_maintenance_policy", sa.column("id", sa.Integer()))
    watch = sa.table("selection_product_watch", sa.column("managed", sa.Boolean()), sa.column("tier", sa.String()))
    if connection.execute(sa.select(policy.c.id).limit(1)).first() or connection.execute(
        sa.select(watch.c.tier).where(sa.or_(watch.c.managed.is_(True), watch.c.tier != "focus")).limit(1),
    ).first():
        raise ValueError("已有商品维护配置，请备份并人工确认后回退，禁止静默丢弃维护安排")
    for name in ["last_error", "last_success_at", "last_attempt_at", "retry_count", "managed", "tier"]:
        op.drop_column("selection_product_watch", name)
    op.drop_table("selection_product_maintenance_policy")
