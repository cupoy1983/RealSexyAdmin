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
        assert test_client.get("/order/list").json()["data"]["total"] == 0
        # 测试身份没有权限时，后台配置接口也必须拒绝。
        overrides[get_current_user] = lambda: AuthSchema(user=CoreUserSchema(id=1, is_superuser=False))
        assert test_client.put("/order/config", json={"auto_purchase_enabled": True}).status_code == 403
    finally:
        overrides[get_current_user] = lambda: AuthSchema(user=CoreUserSchema(id=1, is_superuser=True))
        test_client.put("/order/config", json={"auto_purchase_enabled": False, "payment_start": None})
        overrides.pop(get_current_user, None)
        settings.OPERATION_RECORD_METHOD = old
