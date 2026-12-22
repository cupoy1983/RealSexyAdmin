from sqlalchemy import Boolean, ForeignKey, Integer, String, Text, false
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.base_model import MappedBase, ModelMixin, UserMixin

# 经营类型（2026-11-21 AW 轮）：必选两值，中文值有先例 order_detail.order_type。
BUSINESS_TYPE_SELF = "自营"
BUSINESS_TYPE_DROPSHIP = "仓储代发"
BUSINESS_TYPES = (BUSINESS_TYPE_SELF, BUSINESS_TYPE_DROPSHIP)

# 自营归集 tag 的固定 uuid：跨环境幂等 get-or-create 的判据（不靠名字）。
SYSTEM_SELF_TAG_UUID = "ec-system-self-tag"


class StoreModel(ModelMixin, UserMixin):
    """店铺 - 利润核算的最小单位，以快麦店铺id唯一标识"""

    __tablename__: str = "ecommerce_store"
    __table_args__: dict[str, str] = {"comment": "电商店铺"}

    kuaimai_shop_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True, comment="快麦店铺id")
    store_name: Mapped[str] = mapped_column(String(128), nullable=False, index=True, comment="店铺名称")
    kuaimai_short_title: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="已核实的快麦店铺简称")
    platform: Mapped[str] = mapped_column(String(64), nullable=False, comment="所属平台")
    status: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="状态(0:正常 1:停用)")
    dianxiaomi_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False, comment="允许店小秘采集认领",
    )
    # 订单中心单店自动代发开关，既有店铺及新店铺均默认关闭。
    dropship_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    audit_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)

    tags: Mapped[list["TagModel"]] = relationship(
        "TagModel", secondary="ecommerce_store_tag", back_populates="stores",
    )


class TagModel(ModelMixin, UserMixin):
    """负责人(tag) - 对一个或多个店铺负责的人，是间接成本分摊的归集单位"""

    __tablename__: str = "ecommerce_tag"
    __table_args__: dict[str, str] = {"comment": "电商店铺负责人(tag)"}

    # 唯一（§16 C2）：重名判定原先只有 Python 那道闸（Z13），界面并发改一下就能建出两个「张三」，
    # 分摊归集就把一份间接成本拆给两个查不到的人。软删的幽灵行也占名字——负责人删除已改成物理删除。
    tag_name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True, comment="负责人名称")
    description: Mapped[str | None] = mapped_column(Text, default=None, nullable=True, comment="备注")
    status: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="状态(0:正常 1:停用)")
    business_type: Mapped[str] = mapped_column(String(16), nullable=False, comment="经营类型(自营/仓储代发)，必选；存量回填自营（2026-11-21 AW 轮）")
    is_system: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, comment="是否系统归集tag(自营)：受保护不可删/改名/停用/改类型，判据非名字")

    stores: Mapped[list["StoreModel"]] = relationship(
        "StoreModel", secondary="ecommerce_store_tag", back_populates="tags",
    )


class StoreTagModel(MappedBase):
    """店铺-负责人 关联表（多对多，纯关联，不走通用 CRUD，由 StoreModel.tags 维护）"""

    __tablename__: str = "ecommerce_store_tag"
    __table_args__: dict[str, str] = {"comment": "店铺与负责人(tag)关联表"}

    store_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("ecommerce_store.id", ondelete="CASCADE", onupdate="CASCADE"),
        primary_key=True, comment="店铺ID",
    )
    tag_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("ecommerce_tag.id", ondelete="CASCADE", onupdate="CASCADE"),
        primary_key=True, comment="负责人(tag)ID",
    )
