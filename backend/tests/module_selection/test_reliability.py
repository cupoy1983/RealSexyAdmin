from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.plugin.infra.crawler.traffic import TrafficGate
from app.plugin.module_selection.collection import service, worker
from app.plugin.module_selection.collection.assistance import HumanAssistance
from app.plugin.module_selection.collection.runtime import CURRENT_ASSISTANCE, cooldown_result
from app.plugin.module_selection.collection.schema import CollectionIssue, CollectionRequest, CollectionResult


async def test_cooling_worker_does_not_claim_even_manual_job(tmp_path):
    client = SimpleNamespace(traffic_gate=TrafficGate(tmp_path / "traffic.json"), post=AsyncMock())
    client.traffic_gate.cooldown(1800, "http_429")
    assert not await worker.run_once(client, tmp_path / "batches")
    client.post.assert_not_awaited()


def test_429_cooldown_preserves_longer_retry_after(tmp_path):
    gate = TrafficGate(tmp_path / "traffic.json", clock=lambda: 1000)
    result = CollectionResult(request=CollectionRequest(keyword="fixture"), issues=[CollectionIssue(
        stage="browser", code="http_429", message="fixture", retry_after_seconds=3600,
    )])
    cooldown_result(gate, result)
    assert TrafficGate(tmp_path / "traffic.json", clock=lambda: 1000).remaining == 3600


@pytest.mark.parametrize("outcome", ["timeout", "local_error", "stopped"])
def test_local_assistance_failure_does_not_add_platform_cooldown(tmp_path, outcome):
    gate = TrafficGate(tmp_path / "traffic.json", clock=lambda: 1000)
    result = CollectionResult(request=CollectionRequest(keyword="fixture"), status="blocked",
                              assistance_requested=True, assistance_outcome=outcome,
                              issues=[CollectionIssue(stage="detail", code="human_verification", message="fixture")])
    cooldown_result(gate, result)
    assert gate.remaining == 0
    assert result.status == "blocked" and not result.assistance_resolved
    assert result.issues[0].code == "human_verification"


def test_local_assistance_failure_cannot_suppress_independent_429(tmp_path):
    gate = TrafficGate(tmp_path / "traffic.json", clock=lambda: 1000)
    result = CollectionResult(request=CollectionRequest(keyword="fixture"), assistance_requested=True,
                              assistance_outcome="local_error", issues=[
                                  CollectionIssue(stage="detail", code="captcha", message="fixture"),
                                  CollectionIssue(stage="browser", code="http_429", message="fixture", retry_after_seconds=2400),
                              ])
    cooldown_result(gate, result)
    assert gate.remaining == 2400 and gate.state["reason"] == "http_429"


def test_local_assistance_error_does_not_add_generic_browser_cooldown(tmp_path):
    gate = TrafficGate(tmp_path / "traffic.json", clock=lambda: 1000)
    result = CollectionResult(request=CollectionRequest(keyword="fixture"), assistance_requested=True,
                              assistance_outcome="local_error", issues=[
                                  CollectionIssue(stage="detail", code="captcha", message="fixture"),
                                  CollectionIssue(stage="browser", code="browser_closed", message="fixture"),
                              ])
    cooldown_result(gate, result)
    assert gate.remaining == 0


def test_real_restrictions_back_off_per_batch_and_survive_restart(tmp_path):
    path = tmp_path / "traffic.json"
    result = CollectionResult(request=CollectionRequest(keyword="fixture"), issues=[
        CollectionIssue(stage="detail", code="captcha", message="fixture"),
        CollectionIssue(stage="detail", code="human_verification", message="fixture"),
    ])
    for expected in [60, 120, 240, 480, 960, 1800, 1800]:
        gate = TrafficGate(path, clock=lambda: 1000)
        cooldown_result(gate, result)
        assert gate.remaining == expected
    completed = CollectionResult(request=result.request, status="completed")
    cooldown_result(gate, completed)
    assert gate.remaining == 1800  # Existing server protection is never cleared.
    gate = TrafficGate(path, clock=lambda: 3000)
    cooldown_result(gate, result)
    assert gate.remaining == 60


async def test_assistance_capture_error_is_recorded_as_local_failure(monkeypatch, capsys):
    from app.plugin.module_selection.collection import assistance as module

    page = AsyncMock()
    page.on, page.remove_listener = Mock(), Mock()
    page.locator = lambda selector: None
    page.evaluate.return_value = {"width": 100, "height": 100}
    now = 0

    async def advance(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(module.asyncio, "sleep", advance)
    page.screenshot.side_effect = TimeoutError("fixture screenshot secret")
    browser = SimpleNamespace(page=page, verify_host=lambda url: None,
                              evaluate=AsyncMock(return_value={"blocked": "human_verification"}))
    helper = HumanAssistance(None, "1/runs/2", "fixture-lease-token", timeout=20)
    helper.exchange = AsyncMock(return_value=None)
    assert not await helper(browser, "human_verification")
    assert helper.outcome == "local_error"
    assert helper.retry_reason == "assistance_local_error"
    assert page.screenshot.await_count == 4
    assert sum(call.kwargs.get("retry_notice") == "assistance_local_error"
               for call in helper.exchange.call_args_list) == 1
    diagnostics = capsys.readouterr().out
    assert "1/runs/2" in diagnostics and "capture_frame" in diagnostics and "TimeoutError" in diagnostics
    assert "fixture screenshot secret" not in diagnostics


async def test_assistance_wait_expiry_is_not_verification_success():
    helper = HumanAssistance(None, "1/runs/2", "fixture-lease-token", timeout=0)
    helper.exchange = AsyncMock()
    assert not await helper(SimpleNamespace(page=object()), "captcha")
    assert helper.outcome == "timeout" and not helper.resolved


async def test_two_screenshot_timeouts_do_not_close_verification_window(monkeypatch):
    page = AsyncMock()
    page.url = "https://www.amazon.com/dp/B000000001"
    page.on, page.remove_listener = Mock(), Mock()
    page.locator = lambda selector: None
    page.evaluate.return_value = {"width": 100, "height": 100}
    page.screenshot.side_effect = [TimeoutError(), TimeoutError(), b"jpeg"]
    browser = SimpleNamespace(
        page=page,
        verify_host=lambda url: None,
        evaluate=AsyncMock(side_effect=[
            {"blocked": "human_verification"},
            {"blocked": "human_verification"},
            {"blocked": "human_verification"},
            {"blocked": None, "detail": {"asin": "B000000001", "title": "Fixture"}},
        ]),
    )
    monkeypatch.setattr("app.plugin.module_selection.collection.assistance.asyncio.sleep", AsyncMock())
    helper = HumanAssistance(None, "75/runs/80", "fixture")
    helper.cooldown_after_verification = AsyncMock()

    async def exchange(payload=None, *, retry_notice=None):
        if payload and payload["state"] == "waiting":
            return {"id": "resume", "action": "resume"}

    helper.exchange = AsyncMock(side_effect=exchange)

    assert await helper(browser, "human_verification")
    assert page.screenshot.await_count == 3
    assert all(call.kwargs["timeout"] == 12000 for call in page.screenshot.await_args_list)
    waiting = [call.args[0] for call in helper.exchange.call_args_list
               if call.args and call.args[0]["state"] == "waiting"]
    assert len(waiting) == 1 and waiting[0]["image"]
    assert [call.args[0]["state"] for call in helper.exchange.call_args_list if call.args] == [
        "preparing", "frame_unavailable", "frame_unavailable", "waiting", "closed",
    ]
    helper.cooldown_after_verification.assert_awaited_once_with(0, code="human_verification")


async def test_http_failure_not_mistaken_for_asin_missing():
    browser = SimpleNamespace(navigation_info={"http_status": 429, "retry_after_seconds": 600}, evaluate=AsyncMock())
    try:
        await service.snapshot(browser)
        raise AssertionError("HTTP 429 must stop")
    except service.CollectionBlocked as error:
        assert error.code == "http_429" and error.retry_after_seconds == 600
    browser.evaluate.assert_not_awaited()


async def test_verification_resumes_only_after_operator_command(monkeypatch):
    page = AsyncMock()
    page.url = "https://www.amazon.com/dp/B000000001"
    page.on, page.remove_listener = Mock(), Mock()
    page.locator = lambda selector: None
    page.evaluate.return_value = {"width": 100, "height": 100}
    page.screenshot.return_value = b"\xff\xd8\xff\xd9"
    browser = SimpleNamespace(page=page, verify_host=lambda url: None,
                              evaluate=AsyncMock(side_effect=[
                                  {"blocked": "human_verification"},
                                  {"blocked": None, "detail": {"asin": "B000000001", "title": "Fixture"}},
                              ]))
    assistance = HumanAssistance(None, "1/runs/2", "fixture-lease-token")
    assistance.cooldown_after_verification = AsyncMock()
    assistance.exchange = AsyncMock(side_effect=[None, {"id": "fixture", "action": "resume"}, None])
    assert await assistance(browser, "human_verification")
    page.mouse.click.assert_not_awaited()
    assert assistance.exchange.call_args_list[-1].args[0]["state"] == "closed"


async def test_operator_cannot_resume_still_blocked_page(monkeypatch):
    from app.plugin.module_selection.collection import assistance as module

    page = AsyncMock()
    page.on, page.remove_listener = Mock(), Mock()
    page.locator = lambda selector: None
    page.evaluate.return_value = {"width": 100, "height": 100}
    page.screenshot.return_value = b"\xff\xd8\xff\xd9"
    browser = SimpleNamespace(page=page, verify_host=lambda url: None, evaluate=AsyncMock(return_value={"blocked": "captcha"}))
    assistance = HumanAssistance(None, "1/runs/2", "fixture-lease-token")
    assistance.exchange = AsyncMock(side_effect=[None, {"id": "fixture1", "action": "resume"}, {"id": "fixture2", "action": "stop"}, None])
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    assert not await assistance(browser, "captcha")
    page.mouse.click.assert_not_awaited()


async def test_snapshot_rechecks_after_manual_resolution():
    browser = SimpleNamespace(navigation_info={}, evaluate=AsyncMock(side_effect=[{"blocked": "captcha"}, {"blocked": None, "delivery": "10001"}]))
    callback = AsyncMock(return_value=True)
    marker = CURRENT_ASSISTANCE.set(callback)
    try:
        assert (await service.snapshot(browser))["delivery"] == "10001"
    finally:
        CURRENT_ASSISTANCE.reset(marker)
    callback.assert_awaited_once_with(browser, "captcha")


async def test_assistance_recovers_frame_after_notification_network_failure(monkeypatch):
    import httpx

    page = AsyncMock()
    page.url = "https://www.amazon.com/dp/B000000001"
    page.on, page.remove_listener = Mock(), Mock()
    page.locator = lambda selector: None
    page.evaluate.return_value = {"width": 100, "height": 100}
    page.screenshot.side_effect = [TimeoutError("fixture"), b"jpeg"]
    browser = SimpleNamespace(
        page=page, verify_host=lambda url: None,
        evaluate=AsyncMock(side_effect=[
            {"blocked": "captcha"}, {"blocked": "captcha"},
            {"blocked": None, "detail": {"asin": "B000000001", "title": "Fixture"}},
        ]),
    )
    helper = HumanAssistance(None, "74/runs/78", "fixture")
    helper.exchange = AsyncMock(side_effect=[
        None, httpx.ConnectError("fixture"), None, {"id": "resume", "action": "resume"}, None,
    ])
    helper.cooldown_after_verification = AsyncMock()
    sleep = AsyncMock()
    monkeypatch.setattr("app.plugin.module_selection.collection.assistance.asyncio.sleep", sleep)

    assert await helper(browser, "captcha")
    assert helper.resolved and helper.retry_reason == "assistance_local_error"
    assert helper.exchange.call_args_list[1].kwargs == {"retry_notice": "assistance_local_error"}
    assert helper.exchange.call_args_list[2].args[0]["state"] == "frame_unavailable"
    helper.cooldown_after_verification.assert_awaited_once_with(0, code="captcha")
    sleep.assert_awaited_once_with(5)
    page.mouse.click.assert_not_awaited()


async def test_expired_lease_does_not_publish_another_assistance_frame(monkeypatch, capsys):
    import httpx

    page = AsyncMock()
    page.on, page.remove_listener = Mock(), Mock()
    page.locator = lambda selector: None
    page.evaluate.return_value = {"width": 100, "height": 100}
    page.screenshot.return_value = b"jpeg"
    browser = SimpleNamespace(page=page, verify_host=lambda url: None,
                              evaluate=AsyncMock(return_value={"blocked": "captcha"}))
    helper = HumanAssistance(None, "74/runs/78", "fixture")
    denied = httpx.Response(409, request=httpx.Request("POST", "https://fixture"))
    helper.exchange = AsyncMock(side_effect=[None, httpx.HTTPStatusError("fixture secret", request=denied.request,
                                                                   response=denied), None])
    sleep = AsyncMock()
    monkeypatch.setattr("app.plugin.module_selection.collection.assistance.asyncio.sleep", sleep)

    assert not await helper(browser, "captcha")
    assert helper.outcome == "local_error" and helper.retry_reason is None
    assert "publish_frame" in (diagnostics := capsys.readouterr().out) and "HTTP 409" in diagnostics
    assert "fixture secret" not in diagnostics
    sleep.assert_not_awaited()
    page.screenshot.assert_awaited_once()


async def test_assistance_retries_read_only_recheck_without_replaying_resume(monkeypatch, capsys):
    page = AsyncMock()
    page.url = "https://www.amazon.com/dp/B000000001"
    page.on, page.remove_listener = Mock(), Mock()
    page.locator = lambda selector: None
    page.evaluate.return_value = {"width": 100, "height": 100}
    page.screenshot.return_value = b"jpeg"
    browser = SimpleNamespace(
        page=page, verify_host=lambda url: None,
        evaluate=AsyncMock(side_effect=[
            {"blocked": "captcha"}, TimeoutError("private URL"),
            {"blocked": None, "detail": {"asin": "B000000001", "title": "Fixture"}},
        ]),
    )
    helper = HumanAssistance(None, "74/runs/78", "fixture")
    helper.exchange = AsyncMock(side_effect=[None, {"id": "resume", "action": "resume"}, None, None, None])
    helper.cooldown_after_verification = AsyncMock()
    monkeypatch.setattr("app.plugin.module_selection.collection.assistance.asyncio.sleep", AsyncMock())

    assert await helper(browser, "captcha")
    assert helper.resolved and helper.retry_reason == "assistance_local_error"
    page.screenshot.assert_awaited_once()
    page.mouse.click.assert_not_awaited()
    assert "recheck_verification" in (diagnostics := capsys.readouterr().out)
    assert "private URL" not in diagnostics
