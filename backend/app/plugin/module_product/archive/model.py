"""商品档案：快麦 ERP 商品与商品分类树的本地从属副本（表前缀 epc_）。

快麦是唯一权威来源；本地数据由「手动按钮同步」按选中根整体重建（ADR-0046、设计文档第五节）。
"""

from sqlalchemy import JSON, BigInteger, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base_model import MappedBase, ModelMixin, UserMixin


class SellerCatModel(ModelMixin, UserMixin):
    """商品分类树节点：来自 erp.item.seller.cat.list.get（本域类目主数据）。"""

    __tablename__: str = "epc_seller_cat"
    __table_args__: tuple = (
        UniqueConstraint("cid", name="uk_epc_seller_cat_cid"),
        Index("ix_epc_seller_cat_root", "root_cid"),
        Index("ix_epc_seller_cat_parent", "parent_cid"),
        {"comment": "商品分类树节点（快麦 seller cat）"},
    )

    cid: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="快麦分类cid(cid=-1为未分类)")
    parent_cid: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="父级cid(0为一级)")
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="分类名称")
    level: Mapped[int] = mapped_column(Integer, default=1, nullable=False, comment="层级(1为一级)")
    full_name_path: Mapped[str] = mapped_column(Text, default="", nullable=False, comment="物化路径(以/分隔)")
    sort_order: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="快麦返回顺序(同级内按下标排,越小越靠前)"
    )
    code_prefix: Mapped[str] = mapped_column(
        String(32), default="", nullable=False, comment="商家编码前缀(仅末级类目配置,新建商品取此前缀+自增序号)"
    )
    root_cid: Mapped[int | None] = mapped_column(BigInteger, default=None, nullable=True, comment="所属一级根cid")
    source: Mapped[str] = mapped_column(String(32), default="api", nullable=False, comment="来源(api/fullname_backfill)")
    is_inferred: Mapped[bool] = mapped_column(default=False, nullable=False, comment="是否补链推断节点")
    km_created: Mapped[int | None] = mapped_column(BigInteger, default=None, nullable=True, comment="快麦创建时间戳")
    km_modified: Mapped[int | None] = mapped_column(BigInteger, default=None, nullable=True, comment="快麦修改时间戳")
    status: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="状态(0:正常 1:停用)")


class ClassifyDictModel(ModelMixin, UserMixin):
    """快麦类目字典：来自 item.classify.list.get，仅辅助留痕，不参与树与商品归属。"""

    __tablename__: str = "epc_classify_dict"
    __table_args__: tuple = (
        UniqueConstraint("km_id", name="uk_epc_classify_dict_kmid"),
        {"comment": "快麦类目字典（辅助，非主数据）"},
    )

    km_id: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="快麦类目id")
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="类目名称")
    parent_id: Mapped[int] = mapped_column(BigInteger, default=-1, nullable=False, comment="父类目id(-1为顶层)")
    km_created: Mapped[int | None] = mapped_column(BigInteger, default=None, nullable=True, comment="快麦创建时间戳")
    km_modified: Mapped[int | None] = mapped_column(BigInteger, default=None, nullable=True, comment="快麦修改时间戳")
    status: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="状态(0:正常 1:停用)")


class ItemModel(ModelMixin, UserMixin):
    """商品主档本地副本：快麦商品档案的只读镜像 + 写回状态机。"""

    __tablename__: str = "epc_item"
    __table_args__: tuple = (
        UniqueConstraint("sys_item_id", name="uk_epc_item_sys_item_id"),
        UniqueConstraint("outer_id", name="uk_epc_item_outer_id"),
        Index("ix_epc_item_root", "root_cid"),
        Index("ix_epc_item_batch", "sync_batch_id"),
        {"comment": "商品主档本地副本（快麦从属）"},
    )

    sys_item_id: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="快麦系统主商品ID")
    outer_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="主商家编码")
    title: Mapped[str] = mapped_column(String(128), nullable=False, comment="商品名称")
    archive_origin: Mapped[str | None] = mapped_column(String(16), comment="本地建档来源")
    pic_path: Mapped[str | None] = mapped_column(String(512), default=None, nullable=True, comment="主图URL")
    extend_pics: Mapped[list | None] = mapped_column(JSON, default=None, nullable=True, comment="辅图URL列表(<=10)")
    price_output: Mapped[float | None] = mapped_column(Numeric(14, 2), default=None, nullable=True, comment="销售价(读)")
    purchase_price: Mapped[float | None] = mapped_column(Numeric(14, 2), default=None, nullable=True, comment="成本价")
    weight: Mapped[float | None] = mapped_column(Numeric(14, 3), default=None, nullable=True, comment="商品重量(Kg,写回weight)")
    period_cast: Mapped[int | None] = mapped_column(Integer, default=None, nullable=True, comment="保质期(天,写回periodCast)")
    item_request_type: Mapped[int | None] = mapped_column(Integer, default=None, nullable=True, comment="商品类型(新增必填)")
    active_status: Mapped[int] = mapped_column(Integer, default=1, nullable=False, comment="快麦启用状态(1启用0停用)")
    cat_id: Mapped[int | None] = mapped_column(BigInteger, default=None, nullable=True, comment="快麦类目id(辅助快照)")
    classify_snapshot: Mapped[dict | None] = mapped_column(JSON, default=None, nullable=True, comment="类目字典快照(大多为null)")
    seller_cats_snapshot: Mapped[list | None] = mapped_column(JSON, default=None, nullable=True, comment="sellerCats原始快照")
    root_cid: Mapped[int | None] = mapped_column(BigInteger, default=None, nullable=True, comment="同步时选中的根cid")
    sync_batch_id: Mapped[str | None] = mapped_column(String(64), default=None, nullable=True, comment="同步批次号")
    km_created: Mapped[int | None] = mapped_column(BigInteger, default=None, nullable=True, comment="快麦创建时间戳")
    km_modified: Mapped[int | None] = mapped_column(BigInteger, default=None, nullable=True, comment="快麦修改时间戳")
    pub_state: Mapped[str] = mapped_column(String(32), default="idle", nullable=False, comment="写回状态(idle/pending/committed/success/failed)")
    pending_payload: Mapped[dict | None] = mapped_column(JSON, default=None, nullable=True, comment="待提交字段集合(完整可重放)")
    last_writeback_at: Mapped[str | None] = mapped_column(String(32), default=None, nullable=True, comment="最近写回时间")
    status: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="状态(0:正常 1:停用/软删)")


class ItemSellerCatModel(MappedBase):
    """商品↔分类路径关联：一个商品可挂多条 sellerCats 路径。"""

    __tablename__: str = "epc_item_seller_cat"
    __table_args__: tuple = (
        UniqueConstraint("item_id", "seller_cat_cid", name="uk_epc_item_seller_cat_item_cid"),
        Index("ix_epc_item_seller_cat_cid", "seller_cat_cid"),
        {"comment": "商品与商品分类路径关联"},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键ID")
    item_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("epc_item.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False, comment="商品表ID",
    )
    seller_cat_cid: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="分类cid")


class ItemSkuModel(MappedBase):
    """SKU 明细本地副本：写回快麦必须显式带 skus[]，故规格字段全部落库。"""

    __tablename__: str = "epc_item_sku"
    __table_args__: tuple = (
        UniqueConstraint("item_id", "sku_outer_id", name="uk_epc_item_sku_item_outer"),
        Index("ix_epc_item_sku_item", "item_id"),
        {"comment": "商品SKU明细本地副本"},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键ID")
    item_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("epc_item.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False, comment="商品表ID",
    )
    sys_sku_id: Mapped[int | None] = mapped_column(BigInteger, default=None, nullable=True, comment="快麦规格ID(读)")
    sku_outer_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="规格商家编码(读skuOuterId/写outerId)")
    properties_name: Mapped[str] = mapped_column(String(256), nullable=False, comment="规格属性(写分号分隔)")
    sku_pic_path: Mapped[str | None] = mapped_column(String(512), default=None, nullable=True, comment="规格图URL(读)")
    price_output: Mapped[float | None] = mapped_column(Numeric(14, 2), default=None, nullable=True, comment="规格销售价(读)")
    purchase_price: Mapped[float | None] = mapped_column(Numeric(14, 2), default=None, nullable=True, comment="规格成本价")
    weight: Mapped[float | None] = mapped_column(Numeric(14, 3), default=None, nullable=True, comment="规格重量(Kg,写回weight)")
    active_status: Mapped[int] = mapped_column(Integer, default=1, nullable=False, comment="快麦规格启用状态")
    ordinal: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="规格序号")


class SkuDeliveryModel(MappedBase):
    """本系统自有设置，无副本外键，不随快麦同步删除。"""

    __tablename__ = "epc_sku_delivery"
    sku_key: Mapped[str] = mapped_column(String(160), primary_key=True)
    sku_outer_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    delivery_mode: Mapped[str] = mapped_column(String(12), nullable=False, default="unset")
    updated_by: Mapped[int] = mapped_column(Integer, nullable=False)


class SyncBatchModel(ModelMixin, UserMixin):
    """手动同步批次：支撑并发闸与结果审计。"""

    __tablename__: str = "epc_sync_batch"
    __table_args__: tuple = (
        UniqueConstraint("batch_id", name="uk_epc_sync_batch_batch_id"),
        {"comment": "手动同步批次"},
    )

    batch_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="批次UUID")
    root_cid: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="本次选中的根cid")
    root_name: Mapped[str] = mapped_column(String(128), default="", nullable=False, comment="根类目名称")
    status: Mapped[str] = mapped_column(String(32), default="running", nullable=False, comment="running/success/failed")
    trigger: Mapped[str] = mapped_column(String(32), default="manual_button", nullable=False, comment="触发方式")
    item_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="落库商品数")
    cat_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="落库分类节点数")
    message: Mapped[str | None] = mapped_column(Text, default=None, nullable=True, comment="结果说明/失败原因")
