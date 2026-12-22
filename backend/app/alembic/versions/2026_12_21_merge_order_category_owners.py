"""合并订单发布、商品分类关联与快麦历史编码迁移。"""

revision = "ordcatmerge01"
down_revision = ("orderrelease01", "epccatlinks01", "epccodeowner02")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
