"""Store the original 1688 title on formal product source links."""

import sqlalchemy as sa
from alembic import op

revision = "a1688srctitle01"
down_revision = "ecdxstore01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("epc_1688_source", sa.Column("title", sa.String(1000), nullable=True,
                                              comment="1688 原始商品标题"))
    sources = sa.table("epc_1688_source", sa.column("product_id"), sa.column("title"))
    captures = sa.table("epc_captured_product", sa.column("source_id"), sa.column("snapshot", sa.JSON()))
    original = sa.select(captures.c.snapshot["title"].as_string()).where(
        captures.c.source_id == sources.c.product_id
    ).scalar_subquery()
    op.execute(sources.update().where(sources.c.title.is_(None), original.is_not(None)).values(title=original))


def downgrade() -> None:
    op.drop_column("epc_1688_source", "title")
