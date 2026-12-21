"""暂停异常通知：复用已有企业应用身份，默认关闭，仅发送至显式配置的群。"""

import hashlib
import json
import os
from contextvars import ContextVar
from datetime import timedelta
from decimal import Decimal
from functools import lru_cache
from typing import NamedTuple

import httpx
from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import and_, or_, select

from app.config.path_conf import ENV_DIR
from app.config.setting import settings
from app.core.exceptions import CustomException
from app.plugin.infra.integration.dingtalk_ai_notifications import notification_group_id
from app.plugin.infra.integration.dingtalk_client import DingtalkClient
from app.plugin.module_ecommerce.fic_order.model import FicOrderModel, FicPurchaseOrderModel

from .model import PurchaseAttemptModel, SourceOrderModel
from .service import PURCHASE_SALES_REFUND, PURCHASE_SOURCE_CHANGED, utcnow


class NoticeSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ENV_DIR / f".env.{os.getenv('ENVIRONMENT', 'dev')}", extra="ignore", case_sensitive=True)
    ORDER_DINGTALK_NOTIFY_ENABLED: bool = False
    ORDER_DINGTALK_STREAM_ENABLED: bool = False
    ORDER_DINGTALK_CORP_ID: SecretStr = SecretStr("")
    ORDER_DINGTALK_CONVERSATION_ID: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("DINGTALK_ORDER_PROCESSING_CONVERSATION_ID", "ORDER_DINGTALK_CONVERSATION_ID"),
    )
    ORDER_DROPSHIP_PURCHASES_URL: str = ""


@lru_cache
def notice_settings():
    return NoticeSettings()


class Route(NamedTuple):
    business: str
    system: str
    overdue: int


def routing(row=None):
    env = notice_settings()
    business = getattr(row, "business_group", None) or env.ORDER_DINGTALK_CONVERSATION_ID.get_secret_value()
    return Route(business, notification_group_id(), getattr(row, "overdue_minutes", None) or 30)


current_route = ContextVar("order_notice_route", default=None)


def route():
    return current_route.get() or routing()


async def send_group(redis, content, *, target=None):
    config = notice_settings()
    group = route().business if target is None else target
    if not config.ORDER_DINGTALK_NOTIFY_ENABLED or not group or group == route().system:
        raise CustomException(msg="代发通知未启用或未配置指定群")
    token = await DingtalkClient(redis)._get_v2_access_token()
    # 不打印平台响应、凭据、群标识或请求正文。
    async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
        response = await client.post(
            "https://api.dingtalk.com/v1.0/robot/groupMessages/send",
            headers={"x-acs-dingtalk-access-token": token},
            json={"robotCode": settings.DINGTALK_APP_KEY, "openConversationId": group, "msgKey": "sampleText", "msgParam": json.dumps({"content": content}, ensure_ascii=False)},
        )
        response.raise_for_status()
        result = response.json()
    if not isinstance(result, dict) or not result.get("processQueryKey") or result.get("success") is False:
        raise CustomException(msg="钉钉未确认接受异常通知")


def source_notice_needed():
    source, purchase, attempt = SourceOrderModel, FicPurchaseOrderModel, PurchaseAttemptModel
    # 交易已确认关联后，采购售后通知负责退款状态和实际处理动作。
    linked = select(purchase.key).join(FicOrderModel, FicOrderModel.id == purchase.order_id).join(
        attempt, and_(attempt.active_sid == FicOrderModel.sid, attempt.platform_order_id == purchase.buyer_order_no),
    ).where(FicOrderModel.sid == source.sid, attempt.state == "purchased").correlate(source).exists()
    return or_(source.state == "paused", and_(source.state == "purchased", or_(
        source.reason == PURCHASE_SOURCE_CHANGED,
        and_(source.reason == PURCHASE_SALES_REFUND, ~linked),
    )))


async def notify_one(db, redis, sid):
    row = await db.scalar(select(SourceOrderModel).where(
        SourceOrderModel.sid == sid, source_notice_needed(),
    ).with_for_update().execution_options(populate_existing=True))
    if row is None:
        return "skipped"
    key = hashlib.sha256(json.dumps([row.reason, row.retry_version], ensure_ascii=False).encode()).hexdigest()
    previous = row.notification or {}
    if previous.get("event") == key and previous.get("state") == "sent":
        return "skipped"
    count = int(previous.get("attempts") or 0) if previous.get("event") == key else 0
    config = notice_settings()
    if not config.ORDER_DINGTALK_NOTIFY_ENABLED or not route().business:
        row.notification = {"event": key, "state": "blocked", "attempts": count, "reason": "代发通知未启用或未配置指定群"}
        await db.flush()
        return "blocked"
    try:
        title = "代发订单暂停" if row.state == "paused" else "已采购代发订单出现异常"
        await send_group(redis, f"{title}\n快麦系统订单号：{row.sid}\n原因：{row.reason}\n请在订单中心处理；本通知不会触发下单。")
        state, reason = "sent", "钉钉已接受通知"
    except Exception:
        # 不持久化可能包含凭据／客户字段的底层异常原文；发送失败不改变订单采购状态。
        state, reason = "failed", "通知发送失败，等待下轮重试；订单继续暂停"
    row.notification = {"event": key, "state": state, "attempts": count + 1, "reason": reason, "attempted_at": utcnow().isoformat()}
    await db.flush()
    return state


async def pending_ids(db):
    # 未尝试的优先，再按最早尝试时间轮转，失败项不永久阻塞队尾。
    source = SourceOrderModel
    rows = (await db.execute(select(source.sid, source.notification).where(
        source_notice_needed(),
    ))).all()
    return [sid for sid, notice in sorted(rows, key=lambda row: ((row[1] or {}).get("attempted_at", ""), row[0]))]


async def notify_unpaid(db, redis, now):
    config = notice_settings()
    if not config.ORDER_DINGTALK_NOTIFY_ENABLED or not route().business:
        return 0
    purchase = FicPurchaseOrderModel
    sale = FicOrderModel
    overdue_cutoff = now - timedelta(minutes=route().overdue)
    rows = list(await db.scalars(select(purchase).join(sale, sale.id == purchase.order_id).where(
        purchase.trade_status == "waitbuyerpay", purchase.paid_at.is_(None), purchase.unpaid_since_at.is_not(None),
        purchase.cancel_state.is_(None), purchase.aftersales_issue.is_(None), purchase.refund_sync_issue.is_(False),
        sale.is_cancelled.is_not(True), sale.refund_status.is_(None),
        purchase.synced_at >= now - timedelta(minutes=15),
        or_(purchase.payment_notice_at.is_(None), (
            (purchase.unpaid_since_at <= overdue_cutoff) & purchase.payment_overdue_notice_at.is_(None)
        )),
    ).order_by(purchase.key).with_for_update(of=purchase)))
    if not rows:
        return 0
    overdue = sum(row.unpaid_since_at <= overdue_cutoff for row in rows)
    complete = [row for row in rows if row.payable_amount is not None and row.payable_shipping is not None
                and row.payable_amount >= row.payable_shipping]
    total = sum((row.payable_amount for row in complete), Decimal(0))
    shipping = sum((row.payable_shipping for row in complete), Decimal(0))
    amount_text = (f"已核实金额（{len(complete)} 笔） 商品款 {total - shipping:.2f} 元，"
                   f"运费 {shipping:.2f} 元，合计 {total:.2f} 元。") if complete else ""
    if len(complete) != len(rows):
        amount_text += f"有 {len(rows) - len(complete)} 笔金额待核实。"
    link = config.ORDER_DROPSHIP_PURCHASES_URL.strip()
    await send_group(redis, f"1688 代发待付款 {len(rows)} 笔，超过 {route().overdue} 分钟 {overdue} 笔。\n"
                     f"{amount_text}\n{link or '请在电商中心的采购管理查看。'}")
    for row in rows:
        row.payment_notice_at = row.payment_notice_at or now
        if row.unpaid_since_at <= overdue_cutoff:
            row.payment_overdue_notice_at = row.payment_overdue_notice_at or now
    await db.flush()
    return len(rows)


async def notify_aftersales(db, redis):
    config = notice_settings()
    if not config.ORDER_DINGTALK_NOTIFY_ENABLED or not route().business:
        return
    p = FicPurchaseOrderModel
    rows = (await db.execute(select(p, FicOrderModel.sid).join(FicOrderModel, FicOrderModel.id == p.order_id)
                             .where(p.aftersales_notice.is_not(None)).order_by(p.synced_at, p.key)
                             .limit(10).with_for_update())).all()
    if rows:
        await send_group(redis, "代发采购售后\n" + "\n".join(
            f"销售单 {sid}，采购 {row.buyer_order_no}，{row.aftersales_notice}" for row, sid in rows))
        for row, _ in rows:
            row.aftersales_notice = None


async def notify_cancel_review(db, redis, now):
    config = notice_settings()
    if not config.ORDER_DINGTALK_NOTIFY_ENABLED or not route().business:
        return
    purchase = FicPurchaseOrderModel
    rows = list(await db.scalars(select(purchase).where(
        purchase.cancel_notice_at.is_(None),
        or_(purchase.cancel_state.in_(("needs_review", "closed_other")), (
            purchase.cancel_state.in_(("submitted", "reserved"))
            & (purchase.cancel_requested_at <= now - timedelta(minutes=15))
        )),
    ).order_by(purchase.key).with_for_update()))
    if rows:
        await send_group(redis, f"有 {len(rows)} 笔 1688 代发采购取消结果待核对，请在电商中心采购管理处理。")
        for row in rows:
            row.cancel_notice_at = now
        await db.flush()


async def notify_mobile_conflicts(db, redis):
    if not notice_settings().ORDER_DINGTALK_NOTIFY_ENABLED or not route().business:
        return
    p = FicPurchaseOrderModel
    rows = (await db.execute(select(p, FicOrderModel.sid).join(FicOrderModel, FicOrderModel.id == p.order_id)
                             .where(p.mobile_conflict.is_(True),
                                    p.mobile_notice_pending.is_(True)).order_by(p.key).limit(10).with_for_update())).all()
    if not rows:
        return
    await send_group(redis, "销售与采购收件手机号不一致，请人工核对，暂停付款。" + "、".join(sid for _, sid in rows))
    for purchase, _ in rows:
        purchase.mobile_notice_pending = False
    await db.flush()


async def notify_mapping_changes(db, redis):
    if not notice_settings().ORDER_DINGTALK_NOTIFY_ENABLED or not route().business:
        return
    a = PurchaseAttemptModel
    rows = list(await db.scalars(select(a).where(
        a.snapshot["mapping_notice"].as_string() == "pending",
        a.platform_order_id.is_not(None),
    ).order_by(a.updated_at, a.id).limit(10).with_for_update()))
    if not rows:
        return
    await send_group(redis, "代发映射提醒：本地映射与快麦实际代发规格有差异，已关联原交易，其他校验照常执行。\n"
                     + "\n".join(f"销售单 {row.sid}，1688 采购单 {row.platform_order_id}" for row in rows))
    for row in rows:
        row.snapshot = {**row.snapshot, "mapping_notice": "sent"}
    await db.flush()
