from sqlalchemy import ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from app.core.base_model import ModelMixin, UserMixin

# 成本性质（录入时快照进 nature 列，改字典不翻旧账）。
NATURE_APPORTION = "apportion"
NATURE_FIXED = "fixed"

# 性质用两个字典类型编码（sys_dict_data 无扩展字段，不动框架）。字典走管理界面录 + seed 副本。
DICT_TYPE_APPORTION = "ecommerce_cost_type_apportion"
DICT_TYPE_FIXED = "ecommerce_cost_type_fixed"
# 「其他」类型的 dict_value：选它必填备注。seed 与界面录入须用这个值。
COST_TYPE_OTHER = "other"


class CostDetailModel(ModelMixin, UserMixin):
    """间接成本明细：录入时按分期生成 N 条月度明细，整组共用一个 installment_group。"""

    __tablename__: str = "ecommerce_cost_detail"

    @declared_attr.directive
    def __table_args__(cls) -> tuple:
        tn = cls.__tablename__
        return (
            Index(f"ix_{tn}_created_deleted", "created_time", "is_deleted"),
            Index(f"ix_{tn}_installment_group", "installment_group"),
            Index(f"ix_{tn}_cost_month", "cost_month"),
            {"comment": "电商间接成本明细（分期落库，2026-11-21 AW 轮）"},
        )

    installment_group: Mapped[str] = mapped_column(String(64), nullable=False, comment="分期整组单位(uuid)，整组覆盖式重建")
    cost_month: Mapped[str] = mapped_column(String(7), nullable=False, comment="本期归属月(YYYY-MM)")
    period_index: Mapped[int] = mapped_column(Integer, nullable=False, comment="期序(1-based)")
    periods: Mapped[int] = mapped_column(Integer, nullable=False, comment="总期数(冗余)")
    total_amount: Mapped[Numeric] = mapped_column(Numeric(12, 2), nullable=False, comment="总额(冗余对账)")
    amount: Mapped[Numeric] = mapped_column(Numeric(12, 2), nullable=False, comment="本期金额")
    cost_type: Mapped[str] = mapped_column(String(64), nullable=False, comment="成本类型(字典value)")
    nature: Mapped[str] = mapped_column(String(16), nullable=False, comment="性质(apportion:分摊 fixed:店铺固定)，录入快照")
    store_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("ecommerce_store.id", ondelete="CASCADE", onupdate="CASCADE"),
        default=None, nullable=True, comment="归属店铺ID(固定类必填，分摊类为空)",
    )
    tag_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("ecommerce_tag.id", ondelete="CASCADE", onupdate="CASCADE"),
        default=None, nullable=True, comment="归集负责人ID(分摊类必填，固定类为空)",
    )
    source: Mapped[str] = mapped_column(String(16), default="manual", nullable=False, comment="来源(manual:手工)")
    remark: Mapped[str | None] = mapped_column(Text, default=None, nullable=True, comment="备注(其他类型必填)")


class CostAllocationModel(ModelMixin, UserMixin):
    """成本分摊结果：每店每月间接成本 = Σ 本表 allocated_amount（固定类也落一条）。"""

    __tablename__: str = "ecommerce_cost_allocation"

    @declared_attr.directive
    def __table_args__(cls) -> tuple:
        tn = cls.__tablename__
        return (
            Index(f"ix_{tn}_created_deleted", "created_time", "is_deleted"),
            UniqueConstraint("cost_detail_id", "store_id", name=f"uq_{tn}_detail_store"),
            Index(f"ix_{tn}_month_store", "cost_month", "store_id"),
            {"comment": "电商间接成本分摊结果（精确到分，余数归收入最大店）"},
        )

    cost_month: Mapped[str] = mapped_column(String(7), nullable=False, comment="归属月(YYYY-MM)")
    cost_detail_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("ecommerce_cost_detail.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False, comment="成本明细ID",
    )
    store_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("ecommerce_store.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False, comment="店铺ID",
    )
    allocated_amount: Mapped[Numeric] = mapped_column(Numeric(12, 2), nullable=False, comment="分摊金额(精确到分)")