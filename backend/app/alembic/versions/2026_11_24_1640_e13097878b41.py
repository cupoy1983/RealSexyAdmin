"""epc_item / epc_item_sku 增加重量与保质期字段

Revision ID: e13097878b41
Revises: 4c36ecfea193
Create Date: 2026-11-24 16:40:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e13097878b41'
down_revision: Union[str, None] = '4c36ecfea193'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 商品A23：重量(Kg)商品级+规格级，保质期(天)仅商品级；均可空，写回快麦同名字段。
    with op.batch_alter_table("epc_item", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "weight", sa.Numeric(precision=14, scale=3), nullable=True,
                comment="商品重量(Kg,写回weight)",
            )
        )
        batch_op.add_column(
            sa.Column(
                "period_cast", sa.Integer(), nullable=True,
                comment="保质期(天,写回periodCast)",
            )
        )
    with op.batch_alter_table("epc_item_sku", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "weight", sa.Numeric(precision=14, scale=3), nullable=True,
                comment="规格重量(Kg,写回weight)",
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("epc_item_sku", schema=None) as batch_op:
        batch_op.drop_column("weight")
    with op.batch_alter_table("epc_item", schema=None) as batch_op:
        batch_op.drop_column("period_cast")
        batch_op.drop_column("weight")
