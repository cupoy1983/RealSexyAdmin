"""将自动代发的只读预检结果写入本地订单处理状态。"""

from datetime import UTC, timedelta

from httpx import HTTPError
from sqlalchemy import or_, select

from app.core.exceptions import CustomException
from app.plugin.infra.integration import kuaimai_cli
from app.plugin.module_ecommerce.fic_order.model import FicSyncCheckpointModel
from app.plugin.module_ecommerce.fic_order.query import self_store
from app.plugin.module_ecommerce.store.model import StoreModel

from .model import OrderConfigModel, SourceOrderModel
from .archive_plan import category_root, preparation_enabled
from .service import (
    ARCHIVE_BLOCK, DRAFT_DOMAIN_UNCONFIGURED, RECHECK_CODES, RECHECK_REASONS,
    can_recheck_automatically, purchase_gate, retry_preparation,
)
from .purchase_checks import inspect_purchase
from .validation import failure

REFUND_FRESHNESS = timedelta(minutes=15)
RECHECK_INTERVAL = timedelta(minutes=10)


async def configuration(db, now):
    config = await db.get(OrderConfigModel, 1, populate_existing=True)
    if not config or not config.auto_purchase_enabled or not config.payment_start:
        return None
    progress = await db.get(FicSyncCheckpointModel, "refund", populate_existing=True)
    if not progress or not progress.completed_through or progress.completed_through < now - REFUND_FRESHNESS:
        return None
    return config


async def candidates(db, now, *, limit=10):
    config = await configuration(db, now)
    if config is None:
        return []
    # 自营店铺须通过门禁，批次处理前逐单复核配置。
    stores = list(await db.scalars(select(StoreModel).where(
        StoreModel.dropship_enabled.is_(True), StoreModel.is_deleted.is_(False), self_store(),
    )))
    shops = [store.kuaimai_shop_id for store in stores if not purchase_gate(config, store, now.replace(tzinfo=UTC))]
    if not shops:
        return []
    row = SourceOrderModel
    recover = [row.validation["code"].as_string().in_(RECHECK_CODES), row.reason.in_(RECHECK_REASONS)]
    if preparation_enabled() and category_root() is not None:
        recover.append((row.validation["code"].as_string() == "draft_blocked") & row.reason.contains(ARCHIVE_BLOCK))
    return list(await db.scalars(select(row.sid).where(
        or_(row.state == "pending", (row.state == "paused") & or_(*recover)),
        row.shop_id.in_(shops), row.paid_at >= config.payment_start,
        or_(row.checked_at.is_(None), row.checked_at <= now - RECHECK_INTERVAL),
    ).order_by(row.checked_at, row.paid_at, row.sid).limit(limit)))


async def preflight_one(db, sid, now):
    row = await db.get(SourceOrderModel, sid, with_for_update=True, populate_existing=True)
    if not row or (row.checked_at and row.checked_at > now - RECHECK_INTERVAL):
        return
    recoverable = row.state == "paused" and (
        can_recheck_automatically(row)
        or (retry_preparation(row) and preparation_enabled() and category_root() is not None)
    )
    if row.state != "pending" and not recoverable:
        return
    config = await configuration(db, now)
    if config is None or row.paid_at is None or row.paid_at < config.payment_start:
        return
    store = await db.scalar(select(StoreModel).where(
        StoreModel.kuaimai_shop_id == row.shop_id, StoreModel.is_deleted.is_(False), self_store(),
    ))
    if purchase_gate(config, store, now.replace(tzinfo=UTC)):
        return
    if ((row.validation or {}).get("code") == DRAFT_DOMAIN_UNCONFIGURED
            and not await kuaimai_cli.order_domain_configured()):
        row.checked_at = now
        return

    try:
        result = await inspect_purchase(db, sid, now=now, local_first=True)
    except (CustomException, HTTPError, TimeoutError):
        result = failure("preflight_unavailable", "快麦订单资料读取失败，请人工核对")
    if result["ok"] and result.get("draft_blocks"):
        result = {**result, "ok": False, "code": "draft_blocked", "reason": "，".join(result["draft_blocks"])}
    if result["ok"]:
        if recoverable and row.notification:
            result["previous_notice"] = {"reason": row.reason, "notification": row.notification}
        row.state, row.reason = "pending", "整单采购校验通过"
        row.notification = None
    else:
        state = result["code"] if result["code"] in {"excluded", "self_fulfilled"} else "paused"
        reason = result["reason"][:256]
        if (row.state, row.reason) != (state, reason):
            row.notification = None
        row.state, row.reason = state, reason
    row.validation, row.checked_at = {**result, "mode": "preflight"}, now
    await db.flush()
    return result["ok"] and not result.get("draft_blocks", True) and bool(result.get("draft_plan"))
