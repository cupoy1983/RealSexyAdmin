"""Store the absence count used to calculate a payslip."""

import sqlalchemy as sa
from alembic import op

revision = "iacabsence01"
down_revision = "a1688srctitle01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("iac_salary_payslip", sa.Column("absent_days", sa.Integer(), nullable=True,
                                               comment="生成工资条时的旷工天数"))


def downgrade() -> None:
    op.drop_column("iac_salary_payslip", "absent_days")
