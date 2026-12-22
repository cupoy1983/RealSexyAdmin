"""merge order and product heads

Revision ID: orderrelease01
Revises: epcchoices01, ficmobilelog01
Create Date: 2026-12-18 21:07:58.990440

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'orderrelease01'
down_revision: Union[str, None] = ('epcchoices01', 'ficmobilelog01')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
