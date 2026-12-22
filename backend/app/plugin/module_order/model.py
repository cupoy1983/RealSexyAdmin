"""订单中心来源主单、本地明细快照及运行配置。"""
from datetime import datetime, time

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, Time
from sqlalchemy.orm import Mapped, mapped_column

from sqlalchemy.types import TypeDecorator

from app.core.base_model import MappedBase
from app.utils.crypto_util import CryptoUtil


class ContactJSON(TypeDecorator):
    """保留业务层原地址结构，兼容旧版未加密的地址和采购快照。"""

    impl = JSON
    cache_ok = True

    @staticmethod
    def transform(value, encode):
        if not isinstance(value, dict):
            return value
        result = value.copy()
        if isinstance(result.get("address"), dict):
            result["address"] = ContactJSON.transform(result["address"], encode)
        for key in ("receiverMobile", "receiverPhone", "mobile", "phone"):
            number = result.get(key)
            if isinstance(number, (str, int)) and number:
                if encode:
                    result[key] = CryptoUtil.encrypt(str(number))
                elif isinstance(number, str) and CryptoUtil.is_token(number):
                    result[key] = CryptoUtil.decrypt(number)
        return result

    def process_bind_param(self, value, dialect):
        return self.transform(value, True)

    def process_result_value(self, value, dialect):
        return self.transform(value, False)



class OrderConfigModel(MappedBase):
    __tablename__ = "oc_config"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    auto_purchase_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    payment_start: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    purchase_window_start: Mapped[time | None] = mapped_column(Time)
    purchase_window_end: Mapped[time | None] = mapped_column(Time)
    business_group: Mapped[str | None] = mapped_column(String(256))
    overdue_minutes: Mapped[int | None] = mapped_column(Integer)
    audit_config: Mapped[dict | None] = mapped_column(JSON)
    sync_health: Mapped[dict | None] = mapped_column(JSON)
    cli_expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    supplier_message: Mapped[str | None] = mapped_column(Text)
    sync_cursor: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class GroupCommandModel(MappedBase):
    """仅记录已验明来源的指令，不保存群原文、会话凭据或钉钉人员标识。"""

    __tablename__ = "oc_group_command"
    __table_args__ = (Index("ix_oc_group_command_pending", "replied_at", "received_at"),)
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    channel: Mapped[str] = mapped_column(String(64))
    actor_id: Mapped[int] = mapped_column(Integer)
    sid: Mapped[str] = mapped_column(String(64), index=True)
    action: Mapped[str] = mapped_column(String(24))
    buyer_no: Mapped[str | None] = mapped_column(String(64))
    received_at: Mapped[datetime] = mapped_column(DateTime)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime)
    result: Mapped[str | None] = mapped_column(String(256))
    replied_at: Mapped[datetime | None] = mapped_column(DateTime)
    attempts: Mapped[int] = mapped_column(Integer, default=0)


class SourceOrderModel(MappedBase):
    __tablename__ = "oc_source_order"
    sid: Mapped[str] = mapped_column(String(64), primary_key=True)
    shop_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    source_status: Mapped[str] = mapped_column(String(48), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    reason: Mapped[str] = mapped_column(String(256), nullable=False)
    # 仅保留采购所需字段，不保存整个 ERP 原始报文。
    address: Mapped[dict] = mapped_column(ContactJSON(), nullable=False)
    lines: Mapped[list] = mapped_column(JSON, nullable=False)
    synced_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    audit_result: Mapped[dict | None] = mapped_column(JSON)
    audit_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    source_flags: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    validation: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    retry_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    notification: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class PurchaseAttemptModel(MappedBase):
    """执行意图与历史；active_sid 唯一约束不允许同来源有两个有效尝试。"""
    __tablename__ = "oc_purchase_attempt"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    sid: Mapped[str] = mapped_column(ForeignKey("oc_source_order.sid"), nullable=False, index=True)
    active_sid: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    out_order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    platform_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    method: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    snapshot: Mapped[dict] = mapped_column(ContactJSON(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class OrderActionModel(MappedBase):
    __tablename__ = "oc_order_action"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    sid: Mapped[str] = mapped_column(ForeignKey("oc_source_order.sid"), nullable=False, index=True)
    actor_id: Mapped[int] = mapped_column(Integer, nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    previous_state: Mapped[str] = mapped_column(String(24), nullable=False)
    next_state: Mapped[str] = mapped_column(String(24), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
