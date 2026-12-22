"""本地执行账本与人工恢复；没有任何平台建单调用。"""

from copy import deepcopy
from uuid import uuid4

from sqlalchemy import select

from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.store.model import StoreModel

from .model import GroupCommandModel, OrderActionModel, PurchaseAttemptModel, SourceOrderModel
from .repurchase import history, other_purchase, unresolved_draft_attempt
from .service import OrderService, purchase_gate, utcnow


class OrderRecovery:
    def __init__(self, db):
        self.db = db

    async def locked_source(self, sid):
        row = await self.db.get(SourceOrderModel, sid, with_for_update=True, populate_existing=True)
        if row is None:
            raise CustomException(msg="来源订单不存在")
        return row

    async def active(self, sid):
        return await self.db.scalar(select(PurchaseAttemptModel).where(PurchaseAttemptModel.active_sid == sid))

    async def linked_purchase_exists(self, sid):
        return await other_purchase(self.db, sid)

    async def reserve(self, sid, *, draft=False, existing_draft_key=None):
        """先提交本地意图，再执行一次外部写入。草稿阶段不可提交平台交易。"""
        row = await self.locked_source(sid)
        if await self.active(sid) or await other_purchase(self.db, sid, existing_draft_key):
            raise CustomException(msg="已有采购执行意图或有效采购，请先回查，不可重复提交")
        past = await history(self.db, sid)
        if (past and not draft) or await self.db.scalar(select(PurchaseAttemptModel.id).where(
                PurchaseAttemptModel.sid == sid, unresolved_draft_attempt(),
                PurchaseAttemptModel.id.not_in([a.id for a in past])).limit(1)):
            raise CustomException(msg="旧采购未通过关单及撤销退款复核")
        config = await OrderService(self.db).config()
        store = await self.db.scalar(select(StoreModel).where(StoreModel.kuaimai_shop_id == row.shop_id, StoreModel.is_deleted.is_(False)))
        block = purchase_gate(config, store)
        if block:
            raise CustomException(msg=block)
        if row.state != "pending" or row.checked_at is None or not row.validation or not row.validation.get("ok"):
            raise CustomException(msg="来源未处于待处理且采购校验通过的状态")
        if draft and (row.validation.get("mode") != "preflight" or not row.validation.get("draft_plan")
                      or row.validation.get("draft_blocks") != []):
            raise CustomException(msg="采购草稿预检未通过")
        if not draft and row.validation.get("execution_blocks"):
            raise CustomException(msg="采购预检仍有执行阻碍，请先核对")
        now = utcnow()
        attempt = PurchaseAttemptModel(
            id=uuid4().hex,
            sid=sid,
            active_sid=sid,
            out_order_id=sid,
            method="system",
            state="draft_pending" if draft else "intent",
            snapshot=deepcopy({"address": row.address, "lines": row.lines, "source_flags": row.source_flags, "validation": row.validation}),
            created_at=now,
            updated_at=now,
        )
        self.db.add(attempt)
        row.state, row.reason = "reconciling", "已有执行意图，须确认平台结果后再处理"
        await self.db.flush()
        return attempt

    async def retry(self, sid, actor_id):
        if not actor_id:
            raise CustomException(msg="需要绑定的系统账号")
        row = await self.locked_source(sid)
        config = await OrderService(self.db).config()
        store = await self.db.scalar(select(StoreModel).where(StoreModel.kuaimai_shop_id == row.shop_id, StoreModel.is_deleted.is_(False)))
        # 人工恢复可在工作时段外排队；实际执行时仍由执行器检查时段。
        if not config.auto_purchase_enabled or not store or not store.dropship_enabled or store.is_deleted:
            raise CustomException(msg="总开关或单店开关关闭，请联系管理员开启")
        if config.payment_start is None:
            raise CustomException(msg="请先配置付款起始时间")
        active = await self.active(sid)
        if (row.state == "paused" and active and active.method == "system" and active.state == "draft_ready"
                and not active.platform_order_id and active.snapshot.get("km_purchase_id")
                and not any(active.snapshot.get(k) for k in ("ali_receipt", "ali_conflict", "buyer_login", "ali_buyer_id"))):
            self.db.add(OrderActionModel(id=uuid4().hex, sid=sid, actor_id=actor_id, action="retry",
                                         previous_state=row.state, next_state="reconciling", created_at=utcnow()))
            row.state, row.reason = "reconciling", "等待重新核对原系统草稿，未重新建单"
            row.retry_version += 1
            row.notification = None
            await self.db.flush()
            return {"state": row.state, "changed": True}
        if active or await self.linked_purchase_exists(sid):
            raise CustomException(msg="已有执行意图或有效采购，必须先核对采购结果，不能重新处理")
        if row.state == "pending":
            return {"state": row.state, "changed": False}
        if row.state != "paused":
            raise CustomException(msg="仅暂停订单可重新处理，已采购或结果待核对订单不能恢复")
        self.db.add(OrderActionModel(id=uuid4().hex, sid=sid, actor_id=actor_id, action="retry", previous_state=row.state, next_state="pending", created_at=utcnow()))
        row.state, row.reason = "pending", "人工请求重新处理，等待下一轮读取最新来源并重新校验；尚未下单"
        row.validation, row.checked_at = None, None
        row.retry_version += 1
        row.notification = None
        await self.db.flush()
        return {"state": row.state, "changed": True}

    async def history(self, sid):
        if await self.db.get(SourceOrderModel, sid) is None:
            raise CustomException(msg="来源订单不存在")
        attempts = (await self.db.scalars(select(PurchaseAttemptModel).where(PurchaseAttemptModel.sid == sid).order_by(PurchaseAttemptModel.created_at))).all()
        actions = (await self.db.scalars(select(OrderActionModel).where(OrderActionModel.sid == sid).order_by(OrderActionModel.created_at))).all()
        commands = await self.db.scalars(select(GroupCommandModel).where(
            GroupCommandModel.sid == sid).order_by(GroupCommandModel.received_at.desc()))
        return {
            "commands": [{"actor_id": c.actor_id, "action": c.action, "result": c.result,
                          "received_at": c.received_at, "processed_at": c.processed_at,
                          "reply_pending": c.replied_at is None} for c in commands],
            "attempts": [
                {"id": r.id, "out_order_id": r.out_order_id, "platform_order_id": r.platform_order_id,
                 "km_purchase_code": r.snapshot.get("km_purchase_code"),
                 "pending_receipt": r.snapshot.get("ali_receipt") if not r.platform_order_id else None,
                 "method": r.method, "state": r.state, "created_at": r.created_at, "updated_at": r.updated_at}
                for r in attempts
            ],
            "actions": [{"actor_id": r.actor_id, "action": r.action, "previous_state": r.previous_state, "next_state": r.next_state, "created_at": r.created_at} for r in actions],
        }
