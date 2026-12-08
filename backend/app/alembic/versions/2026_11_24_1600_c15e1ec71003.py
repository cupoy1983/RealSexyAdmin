"""选品每日采集计划及按观测日去重统计，既有观测完整回填。"""

from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from alembic import op

revision = "c15e1ec71003"
down_revision = "c15e1ec71002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("selection_collection_plan",
                    sa.Column("id", sa.Integer(), primary_key=True),
                    sa.Column("enabled", sa.Boolean(), nullable=False),
                    sa.Column("daily_target", sa.Integer(), nullable=False),
                    sa.Column("category_ids", sa.JSON(), nullable=False),
                    sa.Column("revision", sa.Integer(), nullable=False),
                    sa.Column("cursor_day", sa.Date(), nullable=True),
                    sa.Column("cursors", sa.JSON(), nullable=False),
                    sa.Column("next_category", sa.Integer(), nullable=False),
                    sa.Column("paused_reason", sa.String(256), nullable=True),
                    sa.Column("owner_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False))
    daily = op.create_table("selection_daily_product",
                            sa.Column("platform", sa.String(32), primary_key=True),
                            sa.Column("business_day", sa.Date(), primary_key=True),
                            sa.Column("product_id", sa.String(160), primary_key=True),
                            sa.Column("observations", sa.Integer(), nullable=False))
    with op.batch_alter_table("selection_research_task") as batch:
        batch.add_column(sa.Column("origin", sa.String(16), nullable=False, server_default="manual"))
        batch.add_column(sa.Column("plan_day", sa.Date(), nullable=True))
    # 依据每个商品的原始观测时间，不能用任务日期或迁移日期替代。
    run = sa.table("selection_research_run", sa.column("result", sa.JSON()))
    connection = op.get_bind()
    counts = Counter()
    for payload in connection.execute(sa.select(run.c.result).where(run.c.result.is_not(None))).scalars():
        for product in (payload or {}).get("products", []):
            instant = datetime.fromisoformat(product["observed_at"].replace("Z", "+00:00"))
            if instant.tzinfo is None:
                raise ValueError("历史商品缺少带时区的观测时间，停止迁移并人工核对")
            day = instant.astimezone(ZoneInfo("Asia/Shanghai")).date()
            counts[(product.get("platform", "amazon"), day, product.get("product_id") or product["asin"])] += 1
    rows = [{"platform": platform, "business_day": day, "product_id": product_id, "observations": count}
            for (platform, day, product_id), count in counts.items()]
    for offset in range(0, len(rows), 500):
        connection.execute(daily.insert(), rows[offset:offset + 500])


def downgrade():
    with op.batch_alter_table("selection_research_task") as batch:
        batch.drop_column("plan_day")
        batch.drop_column("origin")
    op.drop_table("selection_daily_product")
    op.drop_table("selection_collection_plan")
