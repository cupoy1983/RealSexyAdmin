"""商品中心 · 平台采集会话 A 类测试（不连 Collector、不连库）。"""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.exceptions import CustomException
from app.plugin.module_product.capture import service
from app.plugin.module_product.capture.schema import SessionScopeSchema
from tests.conftest import assert_route

PREFIX = "/product/capture/session"
SCOPE = SessionScopeSchema(platform="1688", session_name="default")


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
        out = service.normalize_status({"state": state, "fresh": True, "saved": True}, SCOPE)
        assert out["display"] == display, state
        assert out["action"] == action, state
        assert out["can_capture"] is can_capture, state
        assert out["state"] == state  # 原始原因码留痕，不被 UI 态覆盖
    # 采集回报「访问被拒」（HTTP 403）：不等于登录失效，按需要验证处理（ADR-0046 决策 14d）
    denied = service.normalize_status({"state": "access_denied", "fresh": True}, SCOPE)
    assert denied["display"] == "verification_required"
    assert denied["action"] == "verify"
    assert denied["can_capture"] is False
    # 未识别的状态一律按「暂时无法判断」兜底，不猜成登录失效
    assert service.normalize_status({"state": "something_new"}, SCOPE)["display"] == "unknown"
    assert service.normalize_status(None, SCOPE)["display"] == "unknown"
    # 只有 valid 放行采集，且不依赖已保存文件是否存在
    assert service.normalize_status({"state": "valid", "saved": False}, SCOPE)["can_capture"] is True
    # 诊断类原因码给具体提示，别一律说成「网络或平台异常」（2026-11-26 实测 browser_start_failed）
    started = service.normalize_status({"state": "unknown", "reason": "browser_start_failed"}, SCOPE)
    assert "浏览器启动失败" in started["hint"]
    assert started["reason"] == "browser_start_failed"
    assert "其他会话" in service.normalize_status({"state": "unknown", "reason": "window_busy"}, SCOPE)["hint"]
    # 没配过的原因码仍走默认提示
    assert "网络或平台异常" in service.normalize_status({"state": "unknown", "reason": "???"}, SCOPE)["hint"]


@pytest.mark.asyncio
async def test_status_degrades_on_network_error() -> None:
    """服务连不上：状态降级 unknown／network_failed，不报掉线、不抛异常。"""
    async def boom(*_args, **_kwargs):
        raise service.CaptureServiceUnavailable("connect timeout")

    with patch.object(service, "_run", boom):
        out = await service.status(SCOPE)
    assert out["state"] == "unknown" and out["display"] == "unknown"
    assert out["reason"] == "network_failed" and out["degraded"] is True
    assert out["action"] == "retry" and out["can_capture"] is False


def test_takeover_entry_must_be_https() -> None:
    """商品A41：接管入口只认 HTTPS，开发允许回环 HTTP；内嵌账密一律拒绝。"""
    assert service._entry_url("https://collector.example.com/entry#access=abc").startswith("https://")
    assert service._entry_url("http://127.0.0.1:18120/entry#access=abc").startswith("http://127.0.0.1")
    for bad in ("http://collector.example.com/entry", "https://user:pass@collector.example.com/entry", ""):
        with pytest.raises(CustomException):
            service._entry_url(bad)


@pytest.mark.asyncio
async def test_client_reads_private_credentials_file(tmp_path) -> None:
    """凭据从私有 JSON 读（CollectorClient.from_file），缺配置只报键名、报错不回显密钥。"""
    with patch.object(service, "capture_settings", lambda: SimpleNamespace(
        CAPTURE_SESSION_CREDENTIALS_FILE="", CAPTURE_SESSION_NAME="default-1688",
    )):
        with pytest.raises(CustomException) as exc:
            service._client()
    assert "CAPTURE_SESSION_CREDENTIALS_FILE" in str(exc.value)
    assert "api_key" not in str(exc.value)

    with patch.object(service, "capture_settings", lambda: SimpleNamespace(
        CAPTURE_SESSION_CREDENTIALS_FILE=str(tmp_path / "missing.json"),
        CAPTURE_SESSION_NAME="default-1688",
    )):
        with pytest.raises(CustomException) as exc:
            service._client()
    assert "不存在" in str(exc.value)

    cred = tmp_path / "product-service-credentials.json"
    cred.write_text(
        json.dumps({"api_url": "http://127.0.0.1:18126/collector/v1", "api_key": "test-key-not-real"}),
        encoding="utf-8",
    )
    with patch.object(service, "capture_settings", lambda: SimpleNamespace(
        CAPTURE_SESSION_CREDENTIALS_FILE=str(cred), CAPTURE_SESSION_NAME="default-1688",
    )):
        client = service._client()
    try:
        assert str(client.client.base_url) == "http://127.0.0.1:18126/collector/v1/"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_capabilities_falls_back_on_invalid_session_name() -> None:
    """会话名非法字符回退默认值，不让前端拿到一个必然 422 的作用域。"""
    async def fake_run(_action, _call):
        return {"platforms": ["1688"]}

    with patch.object(service, "_run", fake_run), patch.object(service, "capture_settings", lambda: SimpleNamespace(
        CAPTURE_SESSION_CREDENTIALS_FILE="x.json", CAPTURE_SESSION_NAME="bad name/with space",
    )):
        out = await service.capabilities()
    assert out["session_name"] == "default-1688"
    assert out["platforms"] == ["1688"]


@pytest.mark.asyncio
async def test_entry_rejects_non_https_url_from_collector() -> None:
    """即使 Collector 回了非 HTTPS 入口，本仓也不放行给前端。"""
    async def fake(*_args, **_kwargs):
        return {"url": "http://evil.example.com/entry#access=x"}

    with patch.object(service, "_run", fake):
        with pytest.raises(CustomException):
            await service.entry("a" * 32)


@pytest.mark.asyncio
async def test_check_passes_force_to_client() -> None:
    """「检查会话」必须 force=True，否则 Collector 会命中 60 秒缓存。"""
    captured: dict[str, object] = {}

    class FakeClient:
        async def check_session(self, platform, session_name, *, force=False):
            captured.update(platform=platform, session_name=session_name, force=force)
            return {"operation_id": "a" * 32, "cached": False}

    async def fake_run(_action, call):
        return await call(FakeClient())

    with patch.object(service, "_run", fake_run):
        out = await service.check(SCOPE, force=True)
    assert out["operation_id"] == "a" * 32
    assert captured == {"platform": "1688", "session_name": "default", "force": True}


def test_canonical_offer_url() -> None:
    """只收 1688 商品详情链接，统一成 detail 域名；分享链接的 query 去掉。"""
    assert (
        service.canonical_offer_url("https://detail.1688.com/offer/1089109644235.html")
        == "https://detail.1688.com/offer/1089109644235.html"
    )
    assert (
        service.canonical_offer_url("https://m.1688.com/offer/1089109644235.html?spm=abc")
        == "https://detail.1688.com/offer/1089109644235.html"
    )
    for bad in (
        "https://detail.1688.com/offer/abc.html",
        "http://evil.example.com/offer/123.html",
        "https://detail.1688.com/page/123.html",
        "",
    ):
        with pytest.raises(CustomException):
            service.canonical_offer_url(bad)


@pytest.mark.asyncio
async def test_submit_job_uses_stable_idempotency_key() -> None:
    """同会话名 + 同链接复用同一幂等键，重复提交不会重复采集。"""
    captured: dict[str, object] = {}

    async def fake_run(_action, call):
        class FakeClient:
            async def submit(self, *, platform, url, session_name, idempotency_key):
                captured.update(platform=platform, url=url, session_name=session_name, key=idempotency_key)
                return {"job_id": "b" * 32, "state": "queued"}

        return await call(FakeClient())

    with patch.object(service, "_run", fake_run):
        out = await service.submit_job("https://m.1688.com/offer/1089109644235.html?spm=1", "default-1688")
    assert out["job_id"] == "b" * 32
    assert captured["url"] == "https://detail.1688.com/offer/1089109644235.html"
    assert captured["platform"] == "1688" and captured["session_name"] == "default-1688"
    expected = hashlib.sha256(b"default-1688:https://detail.1688.com/offer/1089109644235.html").hexdigest()[:32]
    assert captured["key"] == expected

    # refresh=True 换成新幂等键，让 collector 重新访问 1688
    with patch.object(service, "_run", fake_run):
        await service.submit_job("https://detail.1688.com/offer/1089109644235.html", "default-1688", refresh=True)
    assert captured["key"] != expected

    with patch.object(service, "_run", fake_run):
        request_id = uuid4()
        args = ("https://detail.1688.com/offer/1089109644235.html", "default-1688")
        await service.submit_job(*args, refresh=True, request_id=request_id)
        first_key = captured["key"]
        await service.submit_job(*args, refresh=True, request_id=request_id)
        assert captured["key"] == first_key
        await service.submit_job(*args, refresh=True, request_id=uuid4())
        assert captured["key"] != first_key


@pytest.mark.parametrize("mode", ["new", "old_hit", "old_miss", "unavailable"])
async def test_start_job_only_falls_back_on_unsupported_collector_route(monkeypatch, mode):
    import httpx

    from app.plugin.infra.crawler.product_jobs.client import ProductJobsClient

    calls = []

    def reply(request):
        path = request.url.path
        calls.append(path)
        if path == "/v1/jobs/start" and mode == "unavailable":
            return httpx.Response(503, json={"code": 503, "msg": "service_unavailable"})
        if path == "/v1/jobs/start" and mode.startswith("old"):
            return httpx.Response(404, json={"code": 404, "msg": "not_found"})
        if path == "/v1/products/current" and mode == "old_miss":
            return httpx.Response(404, json={"code": 404, "msg": "product_not_found"})
        if path == "/v1/products/current":
            return httpx.Response(200, json={"code": 0, "data": {
                "job": {"job_id": "saved"}, "result": {"title": "fixture"},
            }})
        return httpx.Response(202, json={"code": 0, "data": {"job_id": "queued"}})

    monkeypatch.setattr(service, "_client", lambda: ProductJobsClient(
        "https://collector.test/v1", "test-key", transport=httpx.MockTransport(reply),
    ))
    args = ("https://detail.1688.com/offer/123456.html", "default")
    if mode == "unavailable":
        with pytest.raises(CustomException, match="HTTP 503"):
            await service.submit_job(*args, reuse_current=True)
    else:
        result = await service.submit_job(*args, reuse_current=True)
        assert result["job_id"] == ("saved" if mode == "old_hit" else "queued")
    expected = ["/v1/jobs/start"]
    if mode.startswith("old"):
        expected.append("/v1/products/current")
    if mode == "old_miss":
        expected.append("/v1/jobs")
    assert calls == expected


def test_capture_session_routes_registered(test_client: TestClient, auth_headers: dict[str, str]) -> None:
    """六个同源接口都被动态路由发现并挂载（打桩，不连外部 Collector）。"""
    async def unavailable(*_args, **_kwargs):
        raise service.CaptureServiceUnavailable("not connected in unit test")

    cases = [
        ("get", f"{PREFIX}/capabilities"),
        ("get", PREFIX),
        ("post", f"{PREFIX}/check"),
        ("post", f"{PREFIX}/access"),
        ("post", f"{PREFIX}/current-product"),
        ("post", f"{PREFIX}/job"),
        ("post", f"{PREFIX}/job/start"),
        ("get", f"{PREFIX}/job/{'b' * 32}"),
        ("get", f"{PREFIX}/job/{'b' * 32}/result"),
        ("get", f"{PREFIX}/operation/{'a' * 32}"),
        ("post", f"{PREFIX}/operation/{'a' * 32}/entry"),
    ]
    with patch.object(service, "_run", unavailable), patch.object(service, "_client", unavailable):
        for method, path in cases:
            assert_route(test_client, method, path, auth=auth_headers)


def test_current_product_distinguishes_not_found_from_unsupported() -> None:
    """handoff 第 1／2 条：只有 product_not_found 才按「没有结果」处理；
    旧版 Collector 没有该路由（404 非 JSON／405）要单独报版本不满足，不能被当成没商品而自动新建采集。"""
    import asyncio

    import httpx

    class FailingClient:
        def __init__(self, error: Exception) -> None:
            self.error = error

        async def current_product(self, **_kwargs):
            raise self.error

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class OkClient:
        def __init__(self) -> None:
            self.seen: dict[str, str] = {}

        async def current_product(self, *, platform, url):
            self.seen = {"platform": platform, "url": url}
            return {
                "job": {"job_id": "a" * 32, "session_name": "acc-1"},
                "result": {"title": "样例商品"},
            }

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    def http_error(status: int, **kwargs) -> httpx.HTTPStatusError:
        request = httpx.Request("POST", "https://collector.test/collector/v1/products/current")
        response = httpx.Response(status, request=request, **kwargs)
        return httpx.HTTPStatusError("boom", request=request, response=response)

    def run(client) -> dict:
        with patch.object(service, "_client", lambda: client):
            return asyncio.run(
                service.current_product("1688", "https://detail.1688.com/offer/123456.html?spm=x")
            )

    not_found = run(FailingClient(
        http_error(404, json={"code": 404, "msg": "product_not_found", "data": None})
    ))
    assert not_found["available"] is False
    assert not_found["supported"] is True

    old_version = run(FailingClient(http_error(404, text="<html>not found</html>")))
    assert old_version["supported"] is False
    assert "版本不满足" in (old_version["message"] or "")

    no_route = run(FailingClient(http_error(405, text="")))
    assert no_route["supported"] is False

    ok_client = OkClient()
    found = run(ok_client)
    assert found["available"] is True
    assert found["job"]["session_name"] == "acc-1"
    assert found["result"]["title"] == "样例商品"
    # 入口链接带 query 也要规范化后再查，保证和 collector 的 scope 一致
    assert ok_client.seen["url"] == "https://detail.1688.com/offer/123456.html"


def test_current_product_network_error_is_not_empty_result() -> None:
    """网络/鉴权异常照常抛错，不能被前端当成「没有结果」而自动新建采集。"""
    import asyncio

    import httpx

    class DownClient:
        async def current_product(self, **_kwargs):
            raise httpx.ConnectError("collector down")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    with patch.object(service, "_client", lambda: DownClient()):
        with pytest.raises(service.CaptureServiceUnavailable):
            asyncio.run(
                service.current_product("1688", "https://detail.1688.com/offer/123456.html")
            )
