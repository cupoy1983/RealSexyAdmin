"""按采购执行意图和人工回填只读核对 1688 交易。"""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from httpx import HTTPError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.exceptions import CustomException
from app.plugin.infra.integration import ali1688_orders, kuaimai_orders
from app.plugin.module_ecommerce.fic_order.mobile import link_mobile, sync_mobile
from app.plugin.module_ecommerce.fic_order.model import FicOrderModel, FicPurchaseOrderModel
from app.plugin.module_ecommerce.fic_order.purchase_lookup import check_existing_purchase
from app.plugin.module_ecommerce.fic_order.purchase_sync import apply_buyer_view, receiver_mobile
from app.plugin.module_product.mapping.procurement import CatalogError, ProcurementCatalog, number

from .model import PurchaseAttemptModel
from .purchase_returns import check_purchase_amount
from .recovery import OrderRecovery
from .repurchase import history
from .service import OrderService, purchase_identity, timestamp, utcnow
from .validation import address_param


async def pending_intents(db, now, *, limit=20):
    attempt = PurchaseAttemptModel
    return list(await db.scalars(select(attempt.sid).where(
        attempt.active_sid == attempt.sid, attempt.method == "system", attempt.state == "intent",
        attempt.platform_order_id.is_(None), attempt.updated_at <= now - timedelta(minutes=10),
    ).order_by(attempt.updated_at, attempt.sid).limit(limit)))


def compare_detail(response, order_id, address, groups, paid_at, now, *, linked=False, actual_groups=None):
    """只返回差异字段，不把平台的客户原文带到浏览器。"""
    if not isinstance(response, dict) or response.get("success") not in (True, "true"):
        return ["平台回查未成功"]
    data = response.get("result")
    if not isinstance(data, dict):
        return ["平台订单详情缺失"]
    base = data.get("baseInfo") or {}
    if not isinstance(base, dict):
        return ["平台订单基础信息无效"]
    differences = []
    if str(base.get("idOfStr") or base.get("id") or "") != order_id:
        differences.append("订单号不符")
    if base.get("sellerOrder") is not False or not base.get("buyerLoginId"):
        differences.append("未确认当前买家授权身份")
    if base.get("status") not in {"waitbuyerpay", "waitsellersend", "waitbuyerreceive", "success"}:
        differences.append("采购单已关闭或状态待确认")
    if base.get("refund") not in (None, 0, "0", False):
        differences.append("采购单存在退款状态")
    try:
        created = datetime.strptime(str(base.get("createTime")), "%Y%m%d%H%M%S%f%z").astimezone(UTC).replace(tzinfo=None)
        if paid_at is None or not paid_at <= created <= now:
            differences.append("创建时间不在来源付款至本次处理范围")
    except (ValueError, TypeError):
        differences.append("采购创建时间不可确认")
    logistics = data.get("nativeLogistics")
    if not isinstance(logistics, dict):
        differences.append("采购收件信息缺失")
    else:

        def clean(value):
            return "".join(str(value or "").split())

        def matches(left, right):
            if not left or not right:
                return False
            marks = "*•●"
            if not any(ch in left + right for ch in marks):
                return left == right
            if not linked:
                return False
            # 只有原生采购关联和交易回执都验证过才能按可见部分核对。
            if any(ch in right for ch in marks):
                return left == right
            import re
            parts = re.split(r"[*•●]+", left)
            if not right.startswith(parts[0]) or not right.endswith(parts[-1]):
                return False
            pos = len(parts[0])
            for part in parts[1:-1]:
                start = right.find(part, pos + 1)
                if start < 0:
                    return False
                pos = start + len(part)
            return pos < len(right) - len(parts[-1])

        for source, target in (("fullName", "contactPerson"), ("provinceText", "province"), ("cityText", "city"), ("areaText", "area"), ("address", "address")):
            left, right = clean(address.get(source)), clean(logistics.get(target))
            if not matches(left, right):
                differences.append("收件字段不符：" + source)
        phone = clean(address.get("mobile") or address.get("phone"))
        remote_phone = receiver_mobile(data) or clean(logistics.get("mobile"))
        if not matches(phone, remote_phone):
            differences.append("收件联系方式不符")
    actual = defaultdict(Decimal)
    products = data.get("productItems")
    if not isinstance(products, list) or not products:
        differences.append("采购明细缺失")
    else:
        for product in products:
            if not isinstance(product, dict):
                differences.append("采购明细格式无效")
                continue
            if product.get("closeReason") or product.get("status") in {"cancel", "terminated", "closed"}:
                differences.append("采购明细已关闭")
            key = str(product.get("productID") or ""), str(product.get("specId") or "")
            qty = number(product.get("quantity"))
            if not all(key) or qty is None or qty <= 0 or product.get("quantityFactor") not in (None, 1, "1") or product.get("refund") not in (None, 0, "0", False):
                differences.append("规格、数量或退款状态不可确认")
                continue
            actual[key] += qty
        if actual_groups is not None:
            actual_groups.update(actual)
        if dict(actual) != groups and (
            not linked or actual_groups is None or sorted(actual.values()) != sorted(groups.values())
            or any(actual[key] != groups[key] for key in actual.keys() & groups.keys())
        ):
            differences.append("完整商品规格与数量不符")
    return differences


def resolved_trade_lines(lines, original_groups, actual):
    # 保留提交快照。只对能唯一对应的规格建立售后映射，不按列表顺序猜测。
    replacements = {}
    for key, qty in original_groups.items():
        matches = [k for k in actual.keys() - original_groups.keys() if actual[k] == qty]
        if key in actual and actual[key] == qty:
            replacements[key] = key
        elif len(matches) == 1:
            replacements[key] = matches[0]
    resolved = []
    if len(set(replacements.values())) == len(original_groups) == len(actual):
        for line in lines:
            offer, spec = replacements[line["offer_id"], line["spec_id"]]
            resolved.append(dict(line, offer_id=offer, spec_id=spec))
    return resolved


class OrderReconciliation:
    def __init__(self, db):
        self.db = db

    async def source_context(self, sid, *, linked=False):
        config = await OrderService(self.db).config()
        start = config.payment_start
        if linked and start is None:
            start = await self.db.scalar(select(FicOrderModel.paid_at).where(FicOrderModel.sid == sid))
        if start is None:
            raise CustomException(msg="请先配置付款起始时间")
        fresh = await kuaimai_orders.detail(sid)
        try:
            state, reason = await OrderService(self.db).classify(fresh, start)
            if state != "pending":
                raise CustomException(msg="最新来源不可确认采购：" + reason)
            address = address_param(fresh, linked=linked)
            catalog = ProcurementCatalog(self.db)
            groups = defaultdict(Decimal)
            for line in fresh["orders"]:
                target = await catalog.resolve(line)
                groups[(target["offer_id"], target["spec_id"])] += Decimal(str(line["num"]))
        except CatalogError as exc:
            raise CustomException(msg=exc.message) from None
        return fresh, address, dict(groups)

    async def _linked_trade(self, attempt):
        """只读本次草稿的交易号，绝不从同一销售单的历史采购猜测。"""
        snapshot = attempt.snapshot
        receipt = snapshot.get("ali_receipt")
        km_id = snapshot.get("km_purchase_id")
        if not km_id:
            return receipt
        purchase = await self.db.get(FicPurchaseOrderModel, "km:" + str(km_id), populate_existing=True)
        if not purchase or not purchase.buyer_order_no:
            return receipt
        sale = await self.db.get(FicOrderModel, purchase.order_id)
        if (not sale or sale.sid != attempt.sid or purchase.method != "system"
                or purchase.km_purchase_code != snapshot.get("km_purchase_code")
                or receipt not in (None, purchase.buyer_order_no)):
            raise CustomException(msg="代发交易与本次采购记录冲突，请人工核对")
        return purchase.buyer_order_no

    async def recover_intent(self, sid, *, immediate=False):
        """只回查已提交到本地的系统意图，未命中时保留占位。"""
        recovery = OrderRecovery(self.db)
        row = await recovery.locked_source(sid)
        active = await recovery.active(sid)
        now = utcnow()
        if (not active or active.method != "system" or active.state != "intent" or active.platform_order_id
                or active.active_sid != sid or row.paid_at is None or row.paid_at >= now
                or (not immediate and active.updated_at > now - timedelta(minutes=10))):
            return
        active.updated_at = now
        await self.db.flush()
        if active.snapshot.get("km_purchase_id"):
            if active.snapshot.get("ali_conflict"):
                return
            try:
                async with self.db.begin_nested():
                    number = active.snapshot.get("platform_order_no") or await self.db.scalar(
                        select(FicOrderModel.platform_order_no).where(FicOrderModel.sid == sid))
                    if not number:
                        raise CustomException(msg="缺少原平台订单号")
                    order_id = await self._linked_trade(active)
                    if not order_id:
                        order_id = await ali1688_orders.order_by_external_id(row.paid_at, now, number)
                    if not order_id:
                        raise CustomException(msg="原平台订单号未查到交易")
                    snap = {**active.snapshot, "platform_order_no": number, "ali_receipt": order_id}
                    if not snap.get("buyer_login"):
                        # 旧版已提交意图没有账号名，只读取当前唯一授权账号，不拿跨平台 ID 比对。
                        from .ali_dispatch import buyer
                        _, snap["buyer_login"] = await buyer(now)
                    active.snapshot = snap
                    await self.db.flush()
                    await self._confirm(sid, order_id, locked=row)
            except CustomException as exc:
                await self.pause_unknown(sid, exc.msg)
            except (HTTPError, TimeoutError):
                await self.pause_unknown(sid)
            return
        # 先核对来源。快麦采购单号不可用作 1688 交易号。
        km_ok = False
        try:
            sale = await kuaimai_orders.detail(sid)
            expected = active.snapshot.get("km_purchase_code")
            linked = any(line.get("caigouCode") for line in sale.get("orders") or [])
            if expected or linked:
                ref = await check_existing_purchase(sale)
                km_ok = bool(ref and ref.same_items and ref.evidence == "sale_detail"
                             and ref.code == expected and ref.status != "GOODS_CLOSED"
                             and ref.purchase_id == active.snapshot.get("km_purchase_id"))
            else:
                km_ok = str(sale.get("sid")) == sid
        except (CustomException, HTTPError, TimeoutError):
            km_ok = False
        try:
            order_id = await self._linked_trade(active)
            if not order_id:
                order_id = await ali1688_orders.order_by_external_id(row.paid_at, now, sid)
            if order_id and km_ok and not active.snapshot.get("ali_conflict"):
                # 回查失败时撤回本轮确认，保留回查时间和原执行意图。
                async with self.db.begin_nested():
                    await self._confirm(sid, order_id)
                return
        except CustomException as exc:
            if exc.msg.startswith("代发交易"):
                await self.pause_unknown(sid, exc.msg)
                return
        except (HTTPError, TimeoutError):
            pass
        await self.pause_unknown(sid)

    async def pause_unknown(self, sid, issue=None):
        recovery = OrderRecovery(self.db)
        row = await recovery.locked_source(sid)
        active = await recovery.active(sid)
        if active and active.state == "intent" and not active.platform_order_id:
            if not issue and active.snapshot.get("ali_conflict"):
                issue = "快麦代发失败、返回多笔交易或关联不一致"
            reason = (issue or "快麦和 1688 回查未能确认下单结果")[:190] + "，请人工在快麦和 1688 核对，禁止重复下单"
            if (row.state, row.reason) != ("paused", reason):
                row.state, row.reason, row.notification = "paused", reason, None
            active.updated_at = utcnow()
            await self.db.flush()

    async def _confirm(self, sid, order_id, *, locked=None):
        row = locked or await OrderRecovery(self.db).locked_source(sid)
        attempt = await OrderRecovery(self.db).active(sid)
        if not attempt or attempt.method != "system" or attempt.state != "intent":
            raise CustomException(msg="缺少可以自动回查的系统执行意图")
        if row.state not in {"paused", "pending", "reconciling"}:
            raise CustomException(msg="当前订单处理状态不允许关联采购单")
        if attempt.platform_order_id not in (None, order_id):
            raise CustomException(msg="来源已关联其他有效采购单")
        if (attempt.snapshot.get("ali_conflict") or attempt.snapshot.get("ali_receipt") not in (None, order_id)):
            raise CustomException(msg="代发交易回执未完成或存在冲突，请人工核对")
        duplicate = await self.db.scalar(select(PurchaseAttemptModel.id).where(PurchaseAttemptModel.platform_order_id == order_id))
        if duplicate:
            raise CustomException(msg="该采购单已关联本系统订单，请核对处理记录")
        linked = await self._linked_trade(attempt)
        native = bool(attempt.snapshot.get("buyer_login") and attempt.snapshot.get("km_purchase_id") and linked == order_id)
        fresh, address, groups = await self.source_context(sid, linked=True) if native else await self.source_context(sid)
        actual = {} if native else None
        try:
            original_address = address_param(attempt.snapshot["address"], linked=native)
            original_groups = defaultdict(Decimal)
            for line in attempt.snapshot["validation"]["lines"]:
                original_groups[(line["offer_id"], line["spec_id"])] += Decimal(line["quantity"])
            if native:
                identity = [list(key) for key in purchase_identity(fresh["orders"])]
                if identity != attempt.snapshot["validation"]["draft_identity"]:
                    raise ValueError()
            if original_address != address or (not native and dict(original_groups) != dict(groups)):
                raise ValueError()
        except (CatalogError, KeyError, ValueError, TypeError):
            raise CustomException(msg="最新来源或映射与原执行快照不一致，请继续人工核对") from None
        response = await ali1688_orders.detail(order_id)
        now = utcnow()
        differences = compare_detail(response, order_id, address, dict(groups), timestamp(fresh.get("payTime")), now, linked=native, actual_groups=actual)
        if differences:
            raise CustomException(msg="代发交易核对未通过：" + "；".join(differences))
        external = (response["result"].get("baseInfo") or {}).get("outOrderId")
        if linked not in (None, order_id):
            raise CustomException(msg="代发交易与已关联采购记录不符")
        # 历史非原生订单保留旧规则，原生代发在 _link_native 核对平台单号。
        if not linked and str(external or "") != sid:
            raise CustomException(msg="代发交易缺少可靠关联，请人工核对")
        if external:
            attempt.snapshot = {**attempt.snapshot, "observed_out_order_id": str(external)}
        if attempt.snapshot.get("km_purchase_id"):
            await self._link_native(attempt, fresh, response, order_id, now)
            if native and (actual != original_groups or actual != groups):
                resolved = resolved_trade_lines(attempt.snapshot["validation"]["lines"], original_groups, actual)
                attempt.snapshot = {**attempt.snapshot, "mapping_notice": "pending",
                                    "trade_lines": resolved,
                                    "trade_specs": [[o, s, str(q)] for (o, s), q in actual.items()]}
        attempt.platform_order_id, attempt.state, attempt.updated_at = order_id, "purchased", now
        row.state, row.reason = "purchased", "采购单回查核对成功；不表示已付款或发货"
        row.notification = None
        try:
            await self.db.flush()
        except IntegrityError:
            raise CustomException(msg="采购单关联冲突，请刷新处理记录后核对，不重复关联") from None
        return {"changed": True, "state": "purchased", "method": attempt.method}

    async def _link_native(self, attempt, fresh, response, order_id, now):
        snapshot = attempt.snapshot
        base = response["result"]["baseInfo"]
        if not snapshot.get("buyer_login") or base.get("buyerLoginId") != snapshot["buyer_login"]:
            raise CustomException(msg="代发交易与授权买家身份不符")
        number = snapshot.get("platform_order_no")
        if not number or str(fresh.get("tid") or "") != number or str(base.get("outOrderId") or "") != number:
            raise CustomException(msg="代发交易外部编号与原平台订单号不符")
        if snapshot.get("submitted_at"):
            created = datetime.strptime(str(base["createTime"]), "%Y%m%d%H%M%S%f%z").astimezone(UTC).replace(tzinfo=None)
            if created < datetime.fromisoformat(snapshot["submitted_at"]) - timedelta(seconds=10):
                raise CustomException(msg="代发交易早于本次提交，不能复用历史交易")
        code, km_id = snapshot["km_purchase_code"], snapshot["km_purchase_id"]
        if not fresh.get("orders") or any(line.get("caigouCode") != code for line in fresh["orders"]):
            raise CustomException(msg="代发交易的销售子单关联已改变")
        sale = await self.db.scalar(select(FicOrderModel).where(FicOrderModel.sid == attempt.sid).with_for_update())
        purchase = await self.db.get(FicPurchaseOrderModel, "km:" + km_id, with_for_update=True)
        if (not sale or sale.platform_order_no != number or not purchase or purchase.order_id != sale.id or purchase.method != "system"
                or purchase.km_purchase_code != code or purchase.buyer_order_no not in (None, order_id)):
            raise CustomException(msg="代发交易与原采购草稿归属冲突")
        apply_buyer_view(purchase, order_id, response, now=now)
        await sync_mobile(self.db, sale, fresh)
        link_mobile(sale, purchase)
        if await history(self.db, attempt.sid):
            purchase.aftersales_notice = "消费者撤销退款后重购已核实，请检查新采购单"
        purchase.buyer_order_no, purchase.synced_at = order_id, now
        check_purchase_amount(purchase, snapshot)
