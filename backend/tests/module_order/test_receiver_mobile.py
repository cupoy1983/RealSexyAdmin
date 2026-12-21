import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import select

from app.core.database import async_db_session
from app.core.dependencies import AuthPermission
from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.fic_order.controller import router
from app.plugin.module_ecommerce.fic_order.mobile import link_mobile, reveal, summary, sync_mobile
from app.plugin.module_ecommerce.fic_order.model import FicOrderModel, FicPurchaseOrderModel, MobileAccessModel
from app.plugin.module_ecommerce.fic_order.sync import sync_sales_order
from app.plugin.module_order.model import ContactJSON
from app.utils.crypto_util import CryptoUtil


def test_mobile_access(test_client, monkeypatch):
    from unittest.mock import AsyncMock
    from app.plugin.module_order import notification

    send = AsyncMock()
    monkeypatch.setattr(notification, "send_group", send)
    monkeypatch.setattr(notification, "notice_settings", lambda: SimpleNamespace(ORDER_DINGTALK_NOTIFY_ENABLED=True))
    monkeypatch.setattr(notification, "route", lambda: SimpleNamespace(business="fixture"))

    async def run():
        now = datetime(2026, 12, 15)
        raw = dict(sid="MOB-FIX", userId="demo", sysStatus="WAIT_AUDIT",
                   orders=[dict(id="mobile-line", num=1, outerId="DROP-SKU")], receiverMobile="***")
        first, second = "13" + "0" * 9, "15" + "0" * 9
        async with async_db_session() as db:
            await sync_sales_order(db, raw, now)
            sale = await db.scalar(select(FicOrderModel).where(FicOrderModel.sid == raw["sid"]))
            assert not summary(sale)
            purchase = FicPurchaseOrderModel(order_id=sale.id, key="mob-p", buyer_order_no="mob-no",
                synced_at=now, receiver_mobile_encrypted=CryptoUtil.encrypt(first), receiver_mobile_source="1688")
            db.add(purchase)
            await db.flush()
            link_mobile(sale, purchase)
            assert summary(sale) == {"mobile_masked": "130****0000", "mobile_source": "1688"}
            await sync_mobile(db, sale, {"receiverPhone": second})
            await sync_mobile(db, sale, raw)
            assert purchase.mobile_conflict and purchase.mobile_notice_pending
            await db.flush()
            await notification.notify_mobile_conflicts(db, None)
            await notification.notify_mobile_conflicts(db, None)
            send.assert_awaited_once()
            message = send.await_args.args[1]
            assert sale.sid in message and first not in message and second not in message
            assert purchase.mobile_conflict and not purchase.mobile_notice_pending
            assert sale.receiver_mobile_source == "kuaimai" and sale.receiver_mobile_encrypted != second
            assert await reveal(db, 7, sale.sid, None, "view") == second
            assert await reveal(db, 7, sale.sid, purchase.key, "copy") == first
            with pytest.raises(CustomException):
                await reveal(db, 7, sale.sid, "other", "copy")
            logs = list(await db.scalars(select(MobileAccessModel).where(MobileAccessModel.sid == sale.sid)
                                         .order_by(MobileAccessModel.id)))
            assert [(x.actor_id, x.action, x.purchase_key) for x in logs] == [(7, "view", None), (7, "copy", "mob-p")]
            await sync_mobile(db, sale, {"receiverMobile": first})
            assert not purchase.mobile_conflict and not purchase.mobile_notice_pending
            await db.rollback()

    asyncio.run(run())


def test_separate_permission_and_no_generic_log():
    route = next(x for x in router.routes if x.path.endswith("/receiver-mobile"))
    assert type(route) is APIRoute
    checks = [dep.call for dep in route.dependant.dependencies if isinstance(dep.call, AuthPermission)]
    assert {p for check in checks for p in check.permissions} == {"module_order:mobile", "module_order:query"}
    auth = SimpleNamespace(user=SimpleNamespace(id=7, is_superuser=False), permissions=["module_order:query"])
    with pytest.raises(CustomException):
        asyncio.run(next(check for check in checks if "module_order:mobile" in check.permissions)(auth))


def test_snapshot_contact():
    data = {"address": {"mobile": "13" + "0" * 9, "address": "fixture"}}
    adapter = ContactJSON()
    stored = adapter.process_bind_param(data, None)
    assert stored["address"]["mobile"] != data["address"]["mobile"]
    assert adapter.process_result_value(stored, None) == data
    assert adapter.process_result_value(data, None) == data
