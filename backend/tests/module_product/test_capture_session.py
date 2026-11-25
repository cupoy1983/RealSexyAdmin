"""商品中心 · 平台采集会话代理 A 类测试（不连 collector、不连库）。"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.core.exceptions import CustomException
from app.plugin.module_product.capture import service
from app.plugin.module_product.capture.schema import SessionScopeSchema
from tests.conftest import assert_route

PREFIX = "/product/capture/session"
SCOPE = SessionScopeSchema(collector_id="collector-1", platform="1688", account="default")


def test_six_states_map_to_five_ui_states() -> None:
    """商品A36：unknown 与 network_error 合并展示，网络错误绝不判成掉线。"""
    cases = {
        "not_logged_in": ("not_logged_in", "login", False),
        "valid": ("valid", None, True),
        "verification_required": ("verification_required", "verify", False),
        "login_required": ("login_required", "relogin", False),
        "unknown": ("unknown", "retry", False),
        "network_error": ("unknown", "retry", False),
    }
    for state, (display, action, can_capture) in cases.items():
        out = service.normalize_status({"state": state, "online": True, "fresh": True}, SCOPE)
        assert out["display"] == display, state
        assert out["action"] == action, state
        assert out["can_capture"] is can_capture, state
        assert out["state"] == state  # 原始原因码留痕，不被 UI 态覆盖
    # 未知状态一律按「暂时无法判断」兜底，不猜成登录失效
    assert service.normalize_status({"state": "something_new"}, SCOPE)["display"] == "unknown"
    assert service.normalize_status(None, SCOPE)["display"] == "unknown"
    # 执行端离线时，即便 state=valid 也不放行采集
    assert service.normalize_status({"state": "valid", "online": False}, SCOPE)["can_capture"] is False


@pytest.mark.asyncio
async def test_status_degrades_on_network_error() -> None:
    """服务连不上：状态降级 unknown／network_failed，不报掉线、不抛异常。"""
    async def boom(*_args, **_kwargs):
        raise service.CaptureServiceUnavailable("connect timeout")

    with patch.object(service, "_request", boom):
        out = await service.status(SCOPE)
    assert out["state"] == "unknown" and out["display"] == "unknown"
    assert out["reason"] == "network_failed" and out["degraded"] is True
    assert out["action"] == "retry" and out["can_capture"] is False


def test_takeover_entry_must_be_https() -> None:
    """商品A41：接管入口只认生产可达 HTTPS，回环 HTTP 与内嵌账密一律拒绝。"""
    assert service._https_entry("https://collector.example.com/entry#access=abc").startswith("https://")
    for bad in (
        "http://127.0.0.1:18120/entry#access=abc",
        "http://collector.example.com/entry",
        "https://user:pass@collector.example.com/entry",
        "",
    ):
        with pytest.raises(CustomException):
            service._https_entry(bad)


def test_base_config_validation_never_echoes_secret() -> None:
    """配置只报缺哪个键，绝不回显令牌；基址必须 HTTPS（dev 回环 HTTP 例外）。"""
    with patch.object(service, "capture_settings", lambda: SimpleNamespace(
        CAPTURE_SESSION_API_BASE="", CAPTURE_SESSION_TOKEN="",
    )):
        with pytest.raises(CustomException) as exc:
            service._base()
    assert "CAPTURE_SESSION_API_BASE" in str(exc.value) and "CAPTURE_SESSION_TOKEN" in str(exc.value)
    assert "SECRET" not in str(exc.value).upper()

    with patch.object(service, "capture_settings", lambda: SimpleNamespace(
        CAPTURE_SESSION_API_BASE="http://evil.example.com/api", CAPTURE_SESSION_TOKEN="Bearer abc123",
    )):
        with pytest.raises(CustomException) as exc:
            service._base()
    assert "HTTPS" in str(exc.value)
    assert "abc123" not in str(exc.value)  # 令牌值不进报错

    with patch.object(service, "capture_settings", lambda: SimpleNamespace(
        CAPTURE_SESSION_API_BASE="https://collector.example.com/api/v1/selection/platform-session/",
        CAPTURE_SESSION_TOKEN="Bearer abc123",
    )):
        base, token = service._base()
    assert base.endswith("platform-session") and token == "Bearer abc123"


@pytest.mark.asyncio
async def test_entry_rejects_non_https_url_from_collector() -> None:
    """即使 collector 回了非 HTTPS 入口，本仓也不放行给前端。"""
    async def fake(*_args, **_kwargs):
        return {"secret": {"url": "http://127.0.0.1:18120/entry#access=x"}}

    with patch.object(service, "_request", fake):
        with pytest.raises(CustomException):
            await service.entry("op-1")


def test_capture_session_routes_registered(test_client: TestClient, auth_headers: dict[str, str]) -> None:
    """六个同源代理接口都被动态路由发现并挂载。"""
    cases = [
        ("get", f"{PREFIX}/capabilities"),
        ("get", PREFIX),
        ("post", f"{PREFIX}/check"),
        ("post", f"{PREFIX}/access"),
        ("get", f"{PREFIX}/operation/op-1"),
        ("post", f"{PREFIX}/operation/op-1/entry"),
    ]
    for method, path in cases:
        assert_route(test_client, method, path, auth=auth_headers)
