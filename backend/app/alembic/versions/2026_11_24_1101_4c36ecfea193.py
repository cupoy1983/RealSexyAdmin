"""epc_seller_cat 增加 code_prefix 末级类目编码前缀

Revision ID: 4c36ecfea193
Revises: 290214efd0ed
Create Date: 2026-11-24 11:01:18.827796

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '4c36ecfea193'
down_revision: Union[str, None] = '290214efd0ed'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 末级类目的商家编码前缀；存量类目默认空串，由管理员按末级类目逐一配置。
    with op.batch_alter_table("epc_seller_cat", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "code_prefix",
                sa.String(length=32),
                nullable=False,
                server_default="",
                comment="商家编码前缀(仅末级类目配置,新建商品取此前缀+自增序号)",
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("epc_seller_cat", schema=None) as batch_op:
        batch_op.drop_column("code_prefix")
