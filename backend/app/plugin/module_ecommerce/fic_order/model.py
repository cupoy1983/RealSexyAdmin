"""快麦销售主单与子单。旧版 Excel 订单使用各自的模型。"""

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, false
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base_model import MappedBase


class FicOrderModel(MappedBase):
    """一条快麦系统订单，以 sid 识别。"""

    __tablename__ = "fic_order"
    __table_args__ = (
        Index("uq_fic_order_sid", "sid", unique=True),
        Index("ix_fic_order_shop_paid", "shop_id", "paid_at"),
        Index("ix_fic_order_source_updated", "source_updated_at"),
        Index("ix_fic_order_platform_no", "platform_order_no"),
    )

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer(), "sqlite"), primary_key=True)
    sid: Mapped[str] = mapped_column(String(64))
    shop_id: Mapped[str] = mapped_column(String(64))
    platform: Mapped[str | None] = mapped_column(String(64))
    platform_order_no: Mapped[str | None] = mapped_column(String(128))
    platform_status: Mapped[str | None] = mapped_column(String(64))
    erp_status: Mapped[str | None] = mapped_column(String(64))
    refund_status: Mapped[str | None] = mapped_column(String(64))
    dropship_status: Mapped[str | None] = mapped_column(String(32))
    is_cancelled: Mapped[bool | None] = mapped_column(Boolean)
    warehouse_id: Mapped[str | None] = mapped_column(String(64))
    tags: Mapped[list[str] | None] = mapped_column(JSON)
    tracking_no: Mapped[str | None] = mapped_column(String(128))
    logistics_company: Mapped[str | None] = mapped_column(String(128))
    receiver_mobile_encrypted: Mapped[str | None] = mapped_column(String(255))
    receiver_mobile_source: Mapped[str | None] = mapped_column(String(16))
    masked_shipping: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    buyer_message: Mapped[str | None] = mapped_column(Text)
    dropship_memo: Mapped[str | None] = mapped_column(Text)
    currency: Mapped[str | None] = mapped_column(String(8))
    paid_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    shipping_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    refund_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    ordered_at: Mapped[datetime | None] = mapped_column(DateTime)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime)
    shipped_at: Mapped[datetime | None] = mapped_column(DateTime)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    source_updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    synced_at: Mapped[datetime] = mapped_column(DateTime)
    purchase_checked_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)


class FicOrderDetailModel(MappedBase):
    """主单下的一条快麦来源子单，保留所属关系。"""

    __tablename__ = "fic_order_detail"
    __table_args__ = (
        Index("ix_fic_order_detail_source", "order_id", "source_detail_id"),
        Index("ix_fic_order_detail_platform_no", "platform_detail_no"),
        Index("ix_fic_order_detail_sku_code", "sku_code"),
    )

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer(), "sqlite"), primary_key=True)
    order_id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer(), "sqlite"), ForeignKey("fic_order.id", name="fk_fic_order_detail_order", ondelete="RESTRICT"))
    source_detail_id: Mapped[str] = mapped_column(String(64))
    belong_sid: Mapped[str | None] = mapped_column(String(64))
    platform_order_no: Mapped[str | None] = mapped_column(String(128))
    platform_detail_no: Mapped[str | None] = mapped_column(String(128))
    platform_item_id: Mapped[str | None] = mapped_column(String(128))
    platform_sku_id: Mapped[str | None] = mapped_column(String(128))
    erp_item_id: Mapped[str | None] = mapped_column(String(64))
    erp_sku_id: Mapped[str | None] = mapped_column(String(64))
    product_code: Mapped[str | None] = mapped_column(String(100))
    sku_code: Mapped[str | None] = mapped_column(String(100))
    km_purchase_code: Mapped[str | None] = mapped_column(String(64), index=True)
    product_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    quantity: Mapped[int] = mapped_column(Integer)
    paid_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    cost_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    refund_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    platform_status: Mapped[str | None] = mapped_column(String(64))
    erp_status: Mapped[str | None] = mapped_column(String(64))
    refund_status: Mapped[str | None] = mapped_column(String(64))
    fulfillment_status: Mapped[str | None] = mapped_column(String(64))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime)
    shipped_at: Mapped[datetime | None] = mapped_column(DateTime)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    source_updated_at: Mapped[datetime | None] = mapped_column(DateTime)


class FicRefundModel(MappedBase):
    """快麦售后工单，关联不到销售订单时仍保留来源记录。"""

    __tablename__ = "fic_refund"
    __table_args__ = (Index("ix_fic_refund_source_sid", "source_sid"),)

    source_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_sid: Mapped[str | None] = mapped_column(String(64))
    shop_id: Mapped[str | None] = mapped_column(String(64))
    order_id: Mapped[int | None] = mapped_column(ForeignKey("fic_order.id", ondelete="RESTRICT"))
    platform_refund_id: Mapped[str | None] = mapped_column(String(128))
    platform_order_no: Mapped[str | None] = mapped_column(String(128))
    goods_status: Mapped[str | None] = mapped_column(String(16))
    requested_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    aftersale_type: Mapped[str] = mapped_column(String(16))
    workorder_status: Mapped[str | None] = mapped_column(String(32))
    platform_status: Mapped[str | None] = mapped_column(String(64))
    system_refund_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    platform_refund_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    applied_at: Mapped[datetime | None] = mapped_column(DateTime)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    source_updated_at: Mapped[datetime] = mapped_column(DateTime)
    synced_at: Mapped[datetime] = mapped_column(DateTime)


class FicRefundDetailModel(MappedBase):
    """售后商品行和确认后的销售子单关联。"""

    __tablename__ = "fic_refund_detail"

    refund_id: Mapped[str] = mapped_column(ForeignKey("fic_refund.source_id", ondelete="RESTRICT"), primary_key=True)
    requested_quantity: Mapped[int | None] = mapped_column(Integer)
    requested_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    source_line_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    order_detail_id: Mapped[int | None] = mapped_column(ForeignKey("fic_order_detail.id", ondelete="RESTRICT"))
    platform_order_no: Mapped[str | None] = mapped_column(String(128))
    platform_item_id: Mapped[str | None] = mapped_column(String(128))
    platform_sku_id: Mapped[str | None] = mapped_column(String(128))
    system_refund_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    platform_refund_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))


class FicSyncCheckpointModel(MappedBase):
    """退款和每日复核的独立断点。"""

    __tablename__ = "fic_sync_checkpoint"

    task: Mapped[str] = mapped_column(String(32), primary_key=True)
    completed_through: Mapped[datetime | None] = mapped_column(DateTime)
    review_target: Mapped[datetime | None] = mapped_column(DateTime)


class FicPurchaseOrderModel(MappedBase):
    """销售订单关联的快麦采购单或已经核实的 1688 交易。"""

    __tablename__ = "fic_purchase_order"

    key: Mapped[str] = mapped_column(String(72), primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("fic_order.id", ondelete="RESTRICT"), index=True)
    km_purchase_code: Mapped[str | None] = mapped_column(String(64), unique=True)
    km_purchase_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    km_external_code: Mapped[str | None] = mapped_column(String(128), index=True)
    source_platform_order_no: Mapped[str | None] = mapped_column(String(128))
    receiver_mobile_source: Mapped[str | None] = mapped_column(String(16))
    mobile_conflict: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    mobile_notice_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    buyer_order_no: Mapped[str | None] = mapped_column(String(64), unique=True)
    receiver_mobile_encrypted: Mapped[str | None] = mapped_column(String(255))
    method: Mapped[str | None] = mapped_column(String(16))
    erp_status: Mapped[str | None] = mapped_column(String(32))
    trade_status: Mapped[str | None] = mapped_column(String(32))
    booked_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    payable_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    payable_shipping: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    unpaid_since_at: Mapped[datetime | None] = mapped_column(DateTime)
    payment_notice_at: Mapped[datetime | None] = mapped_column(DateTime)
    payment_overdue_notice_at: Mapped[datetime | None] = mapped_column(DateTime)
    aftersales: Mapped[dict | None] = mapped_column(JSON)
    aftersales_issue: Mapped[str | None] = mapped_column(String(256))
    aftersales_notice: Mapped[str | None] = mapped_column(String(256))
    refund_sync_issue: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    cancel_state: Mapped[str | None] = mapped_column(String(24))
    cancel_sales_refund_id: Mapped[str | None] = mapped_column(ForeignKey("fic_refund.source_id", ondelete="RESTRICT"))
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime)
    cancel_notice_at: Mapped[datetime | None] = mapped_column(DateTime)
    goods_paid: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    shipping_paid: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    total_paid: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime)
    synced_at: Mapped[datetime] = mapped_column(DateTime)


class FicPurchaseDetailModel(MappedBase):
    __tablename__ = "fic_purchase_order_detail"

    purchase_key: Mapped[str] = mapped_column(ForeignKey("fic_purchase_order.key", ondelete="RESTRICT"), primary_key=True)
    line_key: Mapped[str] = mapped_column(String(160), primary_key=True)
    sale_detail_id: Mapped[int | None] = mapped_column(ForeignKey("fic_order_detail.id", ondelete="RESTRICT"))
    sku_code: Mapped[str | None] = mapped_column(String(100))
    quantity: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    booked_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    tracking_no: Mapped[str | None] = mapped_column(String(128))
    logistics_company: Mapped[str | None] = mapped_column(String(128))


class FicPurchaseRefundModel(MappedBase):
    """买家视角回查确认的 1688 采购退款。"""

    __tablename__ = "fic_purchase_refund"
    refund_no: Mapped[str] = mapped_column(String(72), primary_key=True)
    purchase_key: Mapped[str] = mapped_column(ForeignKey("fic_purchase_order.key", ondelete="RESTRICT"), index=True)
    platform_status: Mapped[str] = mapped_column(String(64))
    entry_ids: Mapped[list] = mapped_column(JSON)
    applied_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    applied_shipping: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    refunded_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    refunded_shipping: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    status_updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    synced_at: Mapped[datetime] = mapped_column(DateTime)


class MobileAccessModel(MappedBase):
    __tablename__ = "fic_mobile_access"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor_id: Mapped[int] = mapped_column(BigInteger)
    sid: Mapped[str] = mapped_column(String(64))
    purchase_key: Mapped[str | None] = mapped_column(String(72))
    action: Mapped[str] = mapped_column(String(8))
    accessed_at: Mapped[datetime] = mapped_column(DateTime)
