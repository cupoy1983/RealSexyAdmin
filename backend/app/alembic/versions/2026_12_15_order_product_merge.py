"""合并订单与产品库迁移链，不含 DDL。"""

revision = "orderidentitymerge01"
down_revision = ("ordernotify01", "epcidentity01")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
