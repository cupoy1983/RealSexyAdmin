"""选品研究任务及不可覆盖的执行批次。"""

import sqlalchemy as sa
from alembic import op

revision = "c15e1ec71001"
down_revision = "be846eafecfe"
branch_labels = None
depends_on = None


def common_columns():
    return [
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键ID"),
        sa.Column("uuid", sa.String(64), nullable=False, comment="UUID全局唯一标识"),
        sa.Column("is_deleted", sa.Boolean(), nullable=False, comment="是否已删除(0:未删除 1:已删除)"),
        sa.Column("created_time", sa.DateTime(timezone=True), nullable=False, comment="创建时间"),
        sa.Column("updated_time", sa.DateTime(timezone=True), nullable=False, comment="更新时间"),
        sa.Column("deleted_time", sa.DateTime(timezone=True), nullable=True, comment="删除时间"),
        *[sa.Column(name, sa.Integer(), sa.ForeignKey("sys_user.id", ondelete="SET NULL", onupdate="CASCADE"),
                    nullable=True, comment=label)
          for name, label in (("created_id", "创建人ID"), ("updated_id", "更新人ID"), ("deleted_id", "删除人ID"))],
    ]


def common_indexes(table):
    for name in ("id", "uuid", "is_deleted", "created_time", "created_id", "updated_id", "deleted_id"):
        # ModelMixin.uuid 的 unique+index 在模型中是一个唯一索引。
        op.create_index(f"ix_{table}_{name}", table, [name], unique=name == "uuid")
    op.create_index(f"ix_{table}_created_deleted", table, ["created_time", "is_deleted"])
    op.create_index(f"ix_{table}_status_deleted", table, ["status", "is_deleted"])


def upgrade():
    op.create_table("selection_research_task", *common_columns(),
                    sa.Column("direction", sa.String(160), nullable=False),
                    sa.Column("platform", sa.String(32), nullable=False),
                    sa.Column("country", sa.String(8), nullable=False),
                    sa.Column("request", sa.JSON(), nullable=False),
                    sa.Column("status", sa.String(24), nullable=False),
                    sa.Column("owner_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
                    sa.Column("active_run_id", sa.Integer(), nullable=True))
    op.create_table("selection_research_run", *common_columns(),
                    sa.Column("task_id", sa.Integer(), sa.ForeignKey("selection_research_task.id"), nullable=False),
                    sa.Column("status", sa.String(24), nullable=False),
                    sa.Column("lease_hash", sa.String(64), nullable=False),
                    sa.Column("lease_until", sa.DateTime(), nullable=False),
                    sa.Column("result", sa.JSON(), nullable=True),
                    sa.Column("result_hash", sa.String(64), nullable=True))
    for table in ("selection_research_task", "selection_research_run"):
        common_indexes(table)
    op.create_index("ix_selection_research_task_status", "selection_research_task", ["status"])
    op.create_index("ix_selection_research_run_task_id", "selection_research_run", ["task_id"])


def downgrade():
    op.drop_table("selection_research_run")
    op.drop_table("selection_research_task")
