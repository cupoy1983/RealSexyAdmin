"""一个类目维护多关键词，不生成额外类目节点。"""

import sqlalchemy as sa
from alembic import op

revision = "c15e1ec71004"
down_revision = "c15e1ec71003"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("selection_category") as batch:
        batch.add_column(sa.Column("search_keywords", sa.JSON(), nullable=True))
    table = sa.table("selection_category", sa.column("id", sa.Integer()), sa.column("search_keyword", sa.String(160)),
                     sa.column("search_keywords", sa.JSON()))
    connection = op.get_bind()
    for row in connection.execute(sa.select(table.c.id, table.c.search_keyword)).mappings().all():
        connection.execute(table.update().where(table.c.id == row["id"]).values(
            search_keywords=[row["search_keyword"]] if row["search_keyword"] else [],
        ))
    with op.batch_alter_table("selection_category") as batch:
        batch.alter_column("search_keywords", existing_type=sa.JSON(), nullable=False)


def downgrade():
    table = sa.table("selection_category", sa.column("search_keywords", sa.JSON()))
    if any(len(value or []) > 1 for value in op.get_bind().execute(sa.select(table.c.search_keywords)).scalars()):
        raise ValueError("存在多关键词配置，回退会丢失信息；请先备份并人工调整后再回退")
    with op.batch_alter_table("selection_category") as batch:
        batch.drop_column("search_keywords")
