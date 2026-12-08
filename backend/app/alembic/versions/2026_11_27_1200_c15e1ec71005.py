"""竞品跟踪及不可覆盖批次的商品查询索引。"""
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "c15e1ec71005"
down_revision = "c15e1ec71004"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("selection_product_watch",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("asin", sa.String(10), nullable=False),
        sa.Column("postal_code", sa.String(5), nullable=False),
        sa.Column("category_id", sa.Integer(), sa.ForeignKey("selection_category.id"), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("interval_hours", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("next_due", sa.DateTime(), nullable=False),
        sa.Column("paused_reason", sa.String(256), nullable=True),
        sa.Column("active_task_id", sa.Integer(), sa.ForeignKey("selection_research_task.id"), nullable=True),
        sa.Column("owner_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.UniqueConstraint("asin", "postal_code", name="uq_selection_watch_market"))
    table = op.create_table("selection_product_observation",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("selection_research_run.id"), nullable=False),
        sa.Column("asin", sa.String(10), nullable=False),
        sa.Column("postal_code", sa.String(5), nullable=False),
        sa.Column("observed_at", sa.DateTime(), nullable=False),
        sa.Column("category_id", sa.Integer(), nullable=True),
        sa.Column("keyword", sa.String(160), nullable=False),
        sa.Column("price", sa.Numeric(18, 2), nullable=True),
        sa.Column("rating", sa.Numeric(3, 2), nullable=True),
        sa.Column("review_count", sa.Integer(), nullable=True),
        sa.Column("title", sa.String(1000), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.UniqueConstraint("run_id", "asin", name="uq_selection_observation_run"))
    op.create_index("ix_selection_observation_history", "selection_product_observation", ["asin", "postal_code", "observed_at"])
    connection = op.get_bind()
    metadata = sa.MetaData()
    runs = sa.Table("selection_research_run", metadata, autoload_with=connection)
    tasks = sa.Table("selection_research_task", metadata, autoload_with=connection)
    # 逐批读取，保留原始 JSON，不重新解析或猜测原观测时间。
    rows = connection.execute(sa.select(runs.c.id, runs.c.result, tasks.c.category_id, tasks.c.request)
                              .join(tasks, tasks.c.id == runs.c.task_id)
                              .where(runs.c.result.is_not(None), runs.c.is_deleted.is_(False), tasks.c.is_deleted.is_(False)))
    for row in rows.mappings():
        result = row["result"] or {}
        request = result.get("request") or row["request"] or {}
        if not request.get("postal_code"):
            continue
        seen = set()
        for product in result.get("products", []):
            asin = product.get("asin")
            if not asin or asin in seen or not product.get("observed_at"):
                continue
            instant = datetime.fromisoformat(product["observed_at"].replace("Z", "+00:00"))
            if instant.tzinfo is None:
                continue
            connection.execute(table.insert().values(
                run_id=row["id"], asin=asin, postal_code=request["postal_code"],
                observed_at=instant.astimezone(UTC).replace(tzinfo=None), category_id=row["category_id"],
                keyword=request.get("keyword", ""), price=product.get("price"), rating=product.get("rating"),
                review_count=product.get("review_count"), title=(product.get("title") or "")[:1000], payload=product))
            seen.add(asin)


def downgrade():
    # 原始观测仍在批次中，但跟踪配置无法自动恢复，拒绝静默丢弃。
    table = sa.table("selection_product_watch", sa.column("id", sa.Integer()))
    if op.get_bind().execute(sa.select(table.c.id).limit(1)).first():
        raise ValueError("存在跟踪配置，请先备份并人工处理后再回退")
    op.drop_index("ix_selection_observation_history", table_name="selection_product_observation")
    op.drop_table("selection_product_observation")
    op.drop_table("selection_product_watch")
