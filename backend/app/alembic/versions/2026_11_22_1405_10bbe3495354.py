"""空壳迁移：占位修复 9e98edb6b57c 的 down_revision

Revision ID: 10bbe3495354
Revises: 3419949be360
Create Date: 2026-11-22 14:05:17.018968

原文件是开发库（sqlite）autogenerate 误生成的重复迁移：
- `add_column('distribution_order_type')` 在 2026_10_28_0138_78ead9f1f211 已添加，
  生产 MySQL 执行会报 Duplicate column；
- 其余全是 `alter_column` 改注释，无结构意义。

保留 revision 与 down_revision 让迁移链连通（9e98edb6b57c 依赖本 revision），
upgrade/downgrade 留空。详见 ADR-0047。
"""
from typing import Sequence, Union

# revision identifiers, used by Alembic.
revision: str = '10bbe3495354'
down_revision: Union[str, None] = '3419949be360'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """空壳：不执行任何 DDL。"""


def downgrade() -> None:
    """空壳：不执行任何 DDL。"""
