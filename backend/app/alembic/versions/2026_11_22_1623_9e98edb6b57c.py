"""epc_seller_cat 增加 sort_order 还原快麦类目顺序

Revision ID: 9e98edb6b57c
Revises: 10bbe3495354
Create Date: 2026-11-22 16:23:09.138616

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '9e98edb6b57c'
down_revision: Union[str, None] = '10bbe3495354'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 同层类目按快麦返回顺序渲染；存量行默认 0，重新同步后由 kuaimai_sync 写入真实下标。
    with op.batch_alter_table("epc_seller_cat", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "sort_order",
                sa.Integer(),
                nullable=False,
                server_default="0",
                comment="快麦返回顺序(同级内按下标排,越小越靠前)",
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("epc_seller_cat", schema=None) as batch_op:
        batch_op.drop_column("sort_order")
