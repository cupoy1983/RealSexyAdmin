"""合并商品采集池与订单中心迁移链，不含 DDL。"""
revision = "ordermerge01"
down_revision = ("capturepool01", "orderbase01")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
