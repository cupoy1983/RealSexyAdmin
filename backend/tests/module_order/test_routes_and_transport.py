import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from app.core.base_schema import AuthSchema, CoreUserSchema
from app.core.dependencies import get_current_user
from app.core.exceptions import CustomException
from app.plugin.infra.integration.kuaimai_orders import search
from app.plugin.module_order.schema import ConfigUpdateSchema


def test_config_rejects_ambiguous_time():
    with pytest.raises(ValueError):
        ConfigUpdateSchema(auto_purchase_enabled=False, payment_start="2026-01-01T00:00:00")
    assert ConfigUpdateSchema(auto_purchase_enabled=False, payment_start="2026-01-01T08:00:00+08:00").payment_start == datetime(2026, 1, 1)


def test_procurement_routes_require_auth(test_client):
    assert test_client.post("/order/check/FIXTURE").status_code == 404
    assert test_client.get("/order-processing/trial/FIXTURE").status_code == 404
    assert test_client.post("/order-processing/trial", json={"sids": ["FIXTURE"]}).status_code == 404
    assert test_client.get('/product/mapping/1688/local-skus').status_code == 401
    assert test_client.get('/product/mapping/1688/local-targets?offer_id=990001').status_code == 401
    assert test_client.put('/product/mapping/1688/local-skus', json={}).status_code == 401


def test_transport_request_and_incomplete_pagination():
    async def run():
        with patch("app.plugin.infra.integration.kuaimai_orders._run", AsyncMock(return_value={"result": 1, "data": {"list": [], "hasNext": False}})) as call:
            await search(datetime(2026, 1, 1), datetime(2026, 1, 2), 2, initial=False, cancelled=True)
            import json
            body = json.loads(call.call_args.args[0][-1])
            assert body["timeType"] == "upd_time"
            assert body["isCancel"] == 1
            assert body["pageNo"] == 2
            assert body["needOrder"] == 1
            assert body["pageSize"] == 500
        with patch("app.plugin.infra.integration.kuaimai_orders._run", AsyncMock(
            return_value={"result": 1, "data": {"total": 0, "hasNext": False}},
        )):
            result = await search(datetime(2026, 1, 1), datetime(2026, 1, 2), 1, initial=False, cancelled=True)
            assert result["list"] == []
        with patch("app.plugin.infra.integration.kuaimai_orders._run", AsyncMock(return_value={"result": 1, "data": {"list": []}})), pytest.raises(CustomException):
            await search(datetime(2026, 1, 1), datetime(2026, 1, 2), 1, initial=True, cancelled=False)
    asyncio.run(run())


def test_http_config_and_permissions(test_client):
    from app.config.setting import settings

    old = settings.OPERATION_RECORD_METHOD
    settings.OPERATION_RECORD_METHOD = []
    overrides = test_client.app.dependency_overrides
    overrides[get_current_user] = lambda: AuthSchema(user=CoreUserSchema(id=1, is_superuser=True))
    try:
        assert test_client.get("/order/config").json()["data"]["auto_purchase_enabled"] is False
        assert test_client.put("/order/config", json={"auto_purchase_enabled": True}).json()["success"] is False
        assert test_client.put("/order/config", json={"auto_purchase_enabled": False, "payment_start": "2026-01-01T08:00:00+08:00"}).json()["success"] is True
        assert test_client.get("/order/list").status_code == 404
        assert test_client.get("/ecommerce/order-processing/list").json()["data"]["total"] == 0
        # 测试身份没有权限时，后台配置接口也必须拒绝。
        overrides[get_current_user] = lambda: AuthSchema(user=CoreUserSchema(id=1, is_superuser=False))
        assert test_client.put("/order/config", json={"auto_purchase_enabled": True}).status_code == 403
        overrides[get_current_user] = lambda: AuthSchema(
            user=CoreUserSchema(id=1, is_superuser=False), permissions=["module_order:query"],
        )
        assert test_client.get("/ecommerce/order-processing/list").status_code == 200
        assert test_client.post("/order/sync").status_code == 403
        overrides[get_current_user] = lambda: AuthSchema(
            user=CoreUserSchema(id=1, is_superuser=False),
            permissions=["module_order:query", "module_order:sync"],
        )
        sync = AsyncMock(return_value={"count": 0})
        with patch("app.plugin.module_order.service.OrderService.sync", sync):
            assert test_client.post("/order/sync").json()["data"]["count"] == 0
            sync.assert_awaited_once()
    finally:
        overrides[get_current_user] = lambda: AuthSchema(user=CoreUserSchema(id=1, is_superuser=True))
        test_client.put("/order/config", json={"auto_purchase_enabled": False, "payment_start": None})
        overrides.pop(get_current_user, None)
        settings.OPERATION_RECORD_METHOD = old


@pytest.mark.parametrize("with_legacy_menu", [False, True])
def test_install_order_menu_preserves_grants(test_client, with_legacy_menu):
    from sqlalchemy import select
    from app.core.database import async_db_session
    from app.modules.system.menu.model import MenuModel as Menu
    from app.modules.system.role.model import RoleMenusModel as Grant, RoleModel as Role
    from app.plugin.module_order.scripts.install_menu import install_processing

    async def run():
        async with async_db_session() as db:
            async def menu(route):
                return await db.scalar(select(Menu).where(Menu.route_name == route))

            async def permissions(role):
                return set(await db.scalars(select(Menu.permission).join(Grant, Grant.menu_id == Menu.id).where(
                    Grant.role_id == role.id, Menu.is_deleted.is_(False), Menu.permission.is_not(None),
                )))

            if with_legacy_menu:
                root = Menu(name="订单中心", type=1, route_name="OrderCenter", route_path="/order-center")
                source = Menu(name="来源订单", type=2, route_name="OrderSource",
                              component_path="module_order/index", permission="module_order:query", parent=root)
                sync = Menu(name="同步", type=3, permission="module_order:sync", parent=source)
                config = Menu(name="配置", type=3, permission="module_order:config", parent=source)
                reader = Role(name="只读", code="order-menu-read")
                operator = Role(name="操作", code="order-menu-ops")
                db.add_all([sync, config, reader, operator])
                await db.flush()
                db.add_all([Grant(role_id=reader.id, menu_id=source.id)] + [
                    Grant(role_id=operator.id, menu_id=item.id) for item in (source, sync, config)
                ])
                await db.flush()

            admin = await db.scalar(select(Role).where(Role.code == "ADMIN"))
            if admin is None:
                admin = Role(name="管理员", code="ADMIN")
                db.add(admin)
                await db.flush()
            await install_processing(db)
            await install_processing(db)
            detail = await menu("EcommerceOrderProcessing")
            settings = await menu("EcommerceDropshipSettings")
            assert detail.parent_id == settings.parent_id == (await menu("Ecommerce")).id
            assert detail.permission == "module_order:query"
            sync_actions = list(await db.scalars(select(Menu).where(
                Menu.parent_id == detail.id, Menu.permission == "module_order:sync",
                Menu.is_deleted.is_(False),
            )))
            assert len(sync_actions) == 1
            assert "module_order:sync" in await permissions(admin)
            if with_legacy_menu:
                assert root.is_deleted and source.is_deleted
                assert sync.id == sync_actions[0].id
                assert config.parent_id == settings.id
                assert await permissions(reader) == {"module_order:query"}
                assert await permissions(operator) == {"module_order:query", "module_order:sync", "module_order:config"}
            else:
                assert await menu("OrderCenter") is None
                assert await menu("OrderSource") is None
            await db.rollback()

    asyncio.run(run())
