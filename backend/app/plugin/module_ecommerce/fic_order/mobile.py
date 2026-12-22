"""订单收件号码只在服务端比对，普通响应仅提供脱敏值。"""
import re
from datetime import UTC, datetime

from sqlalchemy import select

from app.core.exceptions import CustomException
from app.utils.crypto_util import CryptoUtil

from .model import FicOrderModel, FicPurchaseOrderModel, MobileAccessModel


def complete(value):
    mobile = str(value or "").strip()
    return mobile if re.fullmatch(r"1[3-9][0-9]{9}", mobile) else None


def summary(row):
    if not row.receiver_mobile_encrypted:
        return {}
    try:
        value = complete(CryptoUtil.decrypt(row.receiver_mobile_encrypted))
    except CustomException:
        return {"mobile_masked": None, "mobile_error": True}
    if not value:
        return {}
    return {"mobile_masked": value[:3] + "****" + value[-4:], "mobile_source": row.receiver_mobile_source}


def link_mobile(sale, purchase):
    if not purchase.receiver_mobile_encrypted:
        return
    if not sale.receiver_mobile_encrypted:
        sale.receiver_mobile_encrypted = CryptoUtil.encrypt(CryptoUtil.decrypt(purchase.receiver_mobile_encrypted))
        sale.receiver_mobile_source = "1688"
    mismatch = CryptoUtil.decrypt(sale.receiver_mobile_encrypted) != CryptoUtil.decrypt(purchase.receiver_mobile_encrypted)
    if mismatch != bool(purchase.mobile_conflict):
        purchase.mobile_conflict = purchase.mobile_notice_pending = mismatch


async def sync_mobile(db, sale, raw):
    mobile = complete(raw.get("receiverMobile")) or complete(raw.get("receiverPhone"))
    if not mobile:
        return
    if sale.receiver_mobile_encrypted and CryptoUtil.decrypt(sale.receiver_mobile_encrypted) == mobile:
        sale.receiver_mobile_source = "kuaimai"
        return
    sale.receiver_mobile_encrypted = CryptoUtil.encrypt(mobile)
    sale.receiver_mobile_source = "kuaimai"
    for purchase in await db.scalars(select(FicPurchaseOrderModel).where(
        FicPurchaseOrderModel.order_id == sale.id, FicPurchaseOrderModel.receiver_mobile_encrypted.is_not(None)
    ).with_for_update()):
        link_mobile(sale, purchase)


async def reveal(db, actor_id, sid, purchase_key, action):
    if not actor_id or action not in ("view", "copy"):
        raise CustomException(msg="无法确认操作人或操作类型")
    row = await db.scalar(select(FicOrderModel).where(FicOrderModel.sid == sid))
    if row and purchase_key is not None:
        row = await db.scalar(select(FicPurchaseOrderModel).where(
            FicPurchaseOrderModel.order_id == row.id, FicPurchaseOrderModel.key == purchase_key))
    if not row or not row.receiver_mobile_encrypted:
        raise CustomException(msg="该订单没有可查看的收件手机号")
    mobile = complete(CryptoUtil.decrypt(row.receiver_mobile_encrypted))
    if not mobile:
        raise CustomException(msg="收件手机号格式无效")
    db.add(MobileAccessModel(actor_id=actor_id, sid=sid, purchase_key=purchase_key, action=action,
                             accessed_at=datetime.now(UTC).replace(tzinfo=None)))
    await db.flush()
    return mobile
