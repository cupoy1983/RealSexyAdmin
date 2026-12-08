"""类目树及研究任务类目关联，历史自由文本任务保留原文。"""

import sqlalchemy as sa
from alembic import op

revision = "c15e1ec71002"
down_revision = "c15e1ec71001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("selection_category_catalog",
                    sa.Column("id", sa.Integer(), primary_key=True),
                    sa.Column("revision", sa.Integer(), nullable=False))
    op.create_table("selection_category",
                    sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键ID"),
                    sa.Column("uuid", sa.String(64), nullable=False, comment="UUID全局唯一标识"),
                    sa.Column("is_deleted", sa.Boolean(), nullable=False, comment="是否已删除(0:未删除 1:已删除)"),
                    sa.Column("created_time", sa.DateTime(timezone=True), nullable=False, comment="创建时间"),
                    sa.Column("updated_time", sa.DateTime(timezone=True), nullable=False, comment="更新时间"),
                    sa.Column("deleted_time", sa.DateTime(timezone=True), nullable=True, comment="删除时间"),
                    *[sa.Column(name, sa.Integer(), sa.ForeignKey("sys_user.id", ondelete="SET NULL", onupdate="CASCADE"),
                                nullable=True, comment=label)
                      for name, label in (("created_id", "创建人ID"), ("updated_id", "更新人ID"), ("deleted_id", "删除人ID"))],
                    sa.Column("code", sa.String(64), nullable=False, unique=True),
                    sa.Column("name", sa.String(64), nullable=False),
                    sa.Column("parent_id", sa.Integer(), sa.ForeignKey("selection_category.id"), nullable=True),
                    sa.Column("sibling_key", sa.String(256), nullable=False, unique=True),
                    sa.Column("sort_order", sa.Integer(), nullable=False),
                    sa.Column("status", sa.Integer(), nullable=False),
                    sa.Column("search_keyword", sa.String(160), nullable=True),
                    sa.Column("source", sa.String(32), nullable=False),
                    sa.Column("external_id", sa.String(128), nullable=True))
    for name in ("id", "uuid", "is_deleted", "created_time", "created_id", "updated_id", "deleted_id", "parent_id"):
        op.create_index(f"ix_selection_category_{name}", "selection_category", [name], unique=name == "uuid")
    op.create_index("ix_selection_category_created_deleted", "selection_category", ["created_time", "is_deleted"])
    op.create_index("ix_selection_category_status_deleted", "selection_category", ["status", "is_deleted"])
    op.bulk_insert(sa.table("selection_category_catalog", sa.column("id", sa.Integer()), sa.column("revision", sa.Integer())),
                   [{"id": 1, "revision": 0}])
    with op.batch_alter_table("selection_research_task") as batch:
        batch.add_column(sa.Column("category_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("category_path", sa.JSON(), nullable=True))
        batch.create_foreign_key("fk_selection_research_task_category_id_selection_category", "selection_category", ["category_id"], ["id"])
        batch.create_index("ix_selection_research_task_category_id", ["category_id"])


def downgrade():
    with op.batch_alter_table("selection_research_task") as batch:
        batch.drop_index("ix_selection_research_task_category_id")
        batch.drop_constraint("fk_selection_research_task_category_id_selection_category", type_="foreignkey")
        batch.drop_column("category_path")
        batch.drop_column("category_id")
    op.drop_table("selection_category")
    op.drop_table("selection_category_catalog")
