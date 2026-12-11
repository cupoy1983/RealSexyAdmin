import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from app.plugin.module_selection.collection import crawlee_engine, worker
from app.plugin.module_selection.collection.backup import restore_backup, verify_backup
from app.plugin.module_selection.collection.backup_sync import sync_backups
from app.plugin.module_selection.collection.crawlee_engine import PlaywrightPageBrowser, navigation_failure
from app.plugin.module_selection.collection.credentials import CollectorClient, read_credentials, write_credentials
from app.plugin.module_selection.collection.schema import CollectionIssue, CollectionRequest, CollectionResult, MarketProduct, ObservationMetric
from app.plugin.module_selection.collection.service import CollectionBlocked, normalize_product
from app.plugin.module_selection.collection.spool import Spool, single_instance

ROOT = "https://fixture.invalid/api/v1"


def test_machine_client_uses_collector_api_and_never_refreshes_user_session(tmp_path):
    credentials = tmp_path / "machine.json"
    original = {"api_url": ROOT, "auth_type": "machine", "api_key": "selw_" + "a" * 43}
    write_credentials(credentials, original)
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(401, json={"msg": "revoked"})

    async def scenario():
        async with CollectorClient(ROOT, "", credentials, transport=httpx.MockTransport(respond)) as client:
            response = await client.get("capabilities")
            assert response.status_code == 401

    asyncio.run(scenario())
    assert len(requests) == 1
    assert requests[0].url.path == "/api/v1/selection/collector/capabilities"
    assert requests[0].headers["Authorization"] == "Bearer " + original["api_key"]
    assert read_credentials(credentials, ROOT) == original


def pending(tmp_path):
    directory = tmp_path / "batches"
    spool = Spool(tmp_path / "private", ROOT, directory)
    request = CollectionRequest(keyword="fixture")
    job = {"task_id": 1, "run_id": 2, "token": "fixture-lease-secret", "request": request.model_dump(mode="json")}
    name = spool.claim(job)
    result = CollectionResult(request=request, finished_at=datetime.now(UTC))
    path = worker.save_result(directory, result, name)
    spool.finish(1, 2, path)
    return spool, path


def test_upload_lost_response_is_replayed_with_same_payload_after_restart(tmp_path):
    spool, path = pending(tmp_path)
    seen = []

    def respond(request):
        seen.append(json.loads(request.content))
        if len(seen) == 1:
            raise httpx.ReadTimeout("fixture response lost")
        return httpx.Response(200, json={"code": 0, "data": {"replayed": True}})

    async def check():
        async with httpx.AsyncClient(base_url=ROOT + "/selection/research-task/", transport=httpx.MockTransport(respond)) as client:
            with pytest.raises(httpx.ReadTimeout):
                await worker.drain_pending(client, spool)
            restored = Spool(tmp_path / "private", ROOT, tmp_path / "batches")
            assert await worker.drain_pending(client, restored)
            assert not restored.rows("pending")
            assert restored.rows("sent")[0]["lease_token"] is None
    asyncio.run(check())
    assert seen[0] == seen[1]
    assert path.exists() and "fixture-lease-secret" not in path.read_text()


@pytest.mark.parametrize("status", [400, 404, 409, 422])
def test_rejected_old_batches_are_quarantined_without_claiming_or_overwriting(tmp_path, status):
    spool, path = pending(tmp_path)
    original = path.read_bytes()
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(status)

    async def check():
        async with httpx.AsyncClient(base_url=ROOT + "/selection/research-task/", transport=httpx.MockTransport(respond)) as client:
            assert await worker.run_once(client, tmp_path / "batches", spool=spool)
    asyncio.run(check())
    assert len(calls) == 1 and calls[0].endswith("/result")
    assert spool.rows("quarantined")[0]["lease_token"] is None
    assert path.read_bytes() == original


@pytest.mark.parametrize(("first_code", "second_status", "renewal_ok"), [
    ("navigation_timeout", "completed", True),
    ("navigation_timeout", "failed", True),
    ("navigation_timeout", None, False),
    ("human_verification", None, True),
    ("http_429", None, True),
    ("navigation_network_error", "completed", True),
    ("http_503", "completed", True),
    ("http_403", None, True),
    ("http_404", None, True),
    ("http_408", "completed", True),
    ("browser_closed", "completed", True),
    ("page_crashed", "failed", True),
    ("navigation_failed", "completed", True),
    ("new_runtime_failure", "completed", True),
    ("login_required", None, True),
])
async def test_navigation_retry_stays_with_one_claim_and_one_final_result(
    tmp_path, monkeypatch, first_code, second_status, renewal_ok,
):
    directory = tmp_path / "batches"
    spool = Spool(tmp_path / "private", ROOT, directory)
    conditions = CollectionRequest(keyword="fixture")
    batch = {"task_id": 7, "run_id": 11, "token": "fixture-lease", "request": conditions.model_dump(mode="json")}
    started = datetime.now(UTC)
    blocked = first_code in {"human_verification", "login_required", "http_429", "http_403", "http_503"}
    retried = second_status is not None or not renewal_ok
    delay = 480 if first_code == "http_503" else 300
    first = CollectionResult(
        request=conditions, status="blocked" if blocked else "failed", started_at=started, finished_at=started,
        issues=[CollectionIssue(stage="browser", code=first_code, message="fixture",
                                retry_after_seconds=480 if first_code == "http_503" else None)],
    )
    results = [first]
    if second_status is not None:
        results.append(CollectionResult(
            request=conditions, status=second_status, finished_at=datetime.now(UTC),
            issues=first.issues if second_status == "failed" else [],
        ))
    execute_attempt = AsyncMock(side_effect=results)
    monkeypatch.setattr(worker, "execute", execute_attempt)

    loop_heartbeat_started = asyncio.Event()

    async def regular_heartbeat(client, path, token):
        assert path == "7/runs/11" and token == "fixture-lease"
        loop_heartbeat_started.set()
        await asyncio.Event().wait()

    async def wait_for_retry(seconds):
        assert seconds == delay
        assert loop_heartbeat_started.is_set()
        assert [row["run_id"] for row in spool.rows("collecting")] == [11]
        assert not spool.rows("pending") and not directory.exists()

    sleep = AsyncMock(side_effect=wait_for_retry)
    monkeypatch.setattr(worker, "heartbeat", regular_heartbeat)
    monkeypatch.setattr(worker.asyncio, "sleep", sleep)
    calls = []

    def respond(request):
        endpoint = request.url.path.removeprefix("/api/v1/")
        body = json.loads(request.content)
        calls.append((endpoint, body))
        if endpoint == "7/runs/11/heartbeat" and not renewal_ok:
            return httpx.Response(503)
        return httpx.Response(200, json={"code": 0, "data": batch if endpoint == "claim" else None})

    async with httpx.AsyncClient(base_url=ROOT + "/", transport=httpx.MockTransport(respond)) as client:
        client.reliability_version = 1
        client.retry_reason_codes = True
        assert await worker.run_once(client, directory, spool=spool)

    expected_paths = ["claim"]
    if retried:
        sleep.assert_awaited_once_with(delay)
        expected_paths.extend(["7/runs/11/heartbeat"] * 2)
        assert all(body == {"token": "fixture-lease", "retry_notice": first_code} for _, body in calls[1:3])
    else:
        sleep.assert_not_awaited()
    assert [path for path, _ in calls] == [*expected_paths, "7/runs/11/result"]
    assert execute_attempt.await_count == len(results)
    assert [row["run_id"] for row in spool.rows("sent")] == [11]
    assert len(list(directory.glob("*.json"))) == 1
    outcome = CollectionResult.model_validate(calls[-1][1]["result"])
    assert outcome.retry_reason == (first_code if retried else None)
    assert outcome.started_at == started
    assert outcome.status == (second_status or first.status)


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_transient_or_auth_failures_keep_pending_batch(tmp_path, status):
    spool, _ = pending(tmp_path)

    async def check():
        async with httpx.AsyncClient(base_url=ROOT + "/", transport=httpx.MockTransport(lambda request: httpx.Response(status))) as client:
            with pytest.raises(httpx.HTTPStatusError):
                await worker.drain_pending(client, spool)
    asyncio.run(check())
    assert len(spool.rows("pending")) == 1
    assert not spool.rows("quarantined")


def test_spool_is_bound_to_server_and_detects_modified_file(tmp_path):
    spool, path = pending(tmp_path)
    other = Spool(tmp_path / "private", "https://other.invalid/api/v1", tmp_path / "batches")
    assert other.rows("pending") == []
    path.write_text("{}")
    with pytest.raises(ValueError):
        spool.payload(spool.rows("pending")[0])


def test_crash_after_file_save_recovers_result_and_crash_before_save_records_failure(tmp_path):
    spool, path = pending(tmp_path)
    # 模拟已经保存文件但尚未来得及登记 pending 的崩溃窗口。
    with spool.connect() as db:
        db.execute("UPDATE batches SET state='collecting'")
    original = path.read_bytes()
    spool.recover()
    assert path.read_bytes() == original and len(spool.rows("pending")) == 1
    name = spool.claim({"task_id": 3, "run_id": 4, "token": "fixture-lease", "request": CollectionRequest(keyword="next").model_dump(mode="json")})
    spool.recover()
    interrupted = json.loads((tmp_path / "batches" / name).read_text(encoding="utf-8"))
    assert interrupted["status"] == "failed" and interrupted["issues"][0]["code"] == "process_interrupted"


def test_only_one_worker_can_use_state_directory(tmp_path):
    with single_instance(tmp_path):
        with pytest.raises(RuntimeError, match="已有采集端"):
            with single_instance(tmp_path):
                pytest.fail("Second worker acquired same state directory")
    with single_instance(tmp_path):
        pass


def test_rotated_credentials_saved_before_original_request_replay(tmp_path, capsys):
    path = tmp_path / "credentials.json"
    write_credentials(path, {"api_url": ROOT, "access_token": "fixture-old-access", "refresh_token": "fixture-old-refresh"})
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/token/refresh"):
            assert json.loads(request.content) == {"refresh_token": "fixture-old-refresh"}
            return httpx.Response(200, json={"code": 0, "data": {"access_token": "fixture-new-access", "refresh_token": "fixture-new-refresh"}})
        if request.headers["Authorization"] == "Bearer fixture-old-access":
            return httpx.Response(401)
        assert read_credentials(path, ROOT)["refresh_token"] == "fixture-new-refresh"
        return httpx.Response(200, json={"code": 0, "data": None})

    async def check():
        async with CollectorClient(ROOT, "", path, transport=httpx.MockTransport(respond)) as client:
            assert (await client.post("claim")).status_code == 200
    asyncio.run(check())
    assert len(calls) == 3
    assert "fixture-new-refresh" not in capsys.readouterr().out


def test_ambiguous_refresh_blocks_old_token_reuse(tmp_path):
    path = tmp_path / "credentials.json"
    write_credentials(path, {"api_url": ROOT, "access_token": "fixture-access", "refresh_token": "fixture-refresh"})

    def respond(request):
        if request.url.path.endswith("/token/refresh"):
            raise httpx.ReadTimeout("fixture lost refresh response")
        return httpx.Response(401)

    async def check():
        async with CollectorClient(ROOT, "", path, transport=httpx.MockTransport(respond)) as client:
            with pytest.raises(httpx.ReadTimeout):
                await client.post("claim")
    asyncio.run(check())
    with pytest.raises(RuntimeError, match="结果不确定"):
        read_credentials(path, ROOT)


def test_source_metrics_and_identity_are_not_fabricated():
    product = normalize_product({"asin": "A000000001", "title": "Fixture", "recent_purchase_raw": "100+ bought in past month"})
    assert product.product_id == product.asin
    assert product.metrics[0].kind == "purchase_hint" and product.metrics[0].value is None
    assert product.price is None and "missing_fields" in product.quality_flags
    with pytest.raises(ValidationError):
        ObservationMetric(kind="actual_sales", raw="100+", source="amazon", value=100)
    with pytest.raises(ValidationError):
        MarketProduct(asin="A000000001", product_id="different", title="Fixture", url="https://www.amazon.com/dp/A000000001")


@pytest.mark.parametrize("status,expected", [(503, "failed"), (403, "blocked"), (429, "blocked")])
def test_navigation_failure_keeps_http_reason_and_valid_batch_times(status, expected):
    error = RuntimeError("fixture")
    error.status_code = status
    started = datetime.now(UTC)
    result = navigation_failure(CollectionRequest(keyword="fixture"), error, started)
    assert result.status == expected and result.issues[0].code == f"http_{status}"
    assert result.started_at == started and result.finished_at >= started


@pytest.mark.parametrize(("cause", "expected"), [
    (TimeoutError(), "navigation_timeout"),
    (RuntimeError("Page.goto: net::ERR_CONNECTION_RESET"), "navigation_network_error"),
    (RuntimeError("unknown failure"), "navigation_failed"),
    (RuntimeError("Page.wait_for_selector: Target page, context or browser has been closed"), "browser_closed"),
    (RuntimeError("Page.goto: Page crashed"), "page_crashed"),
])
def test_navigation_failure_distinguishes_timeout_and_connection_error(cause, expected):
    outer = RuntimeError("crawler wrapper")
    outer.__cause__ = cause
    result = navigation_failure(CollectionRequest(keyword="fixture"), outer, datetime.now(UTC))
    assert result.status == "failed" and result.issues[0].code == expected


def test_crawlee_preloaded_page_is_not_immediately_requested_again():
    url = "https://www.amazon.com/s?fixture=1"
    page = SimpleNamespace(url=url, goto=AsyncMock())
    browser = PlaywrightPageBrowser(page, preloaded_url=url)
    asyncio.run(browser.navigate(url))
    page.goto.assert_not_called()
    assert browser.preloaded_url is None


def test_redirect_to_other_site_is_not_recorded_as_target_platform():
    url = "https://www.amazon.com/s?fixture=1"
    browser = PlaywrightPageBrowser(SimpleNamespace(url="https://other.invalid/sample"), preloaded_url=url)
    with pytest.raises(CollectionBlocked, match="其他站点"):
        asyncio.run(browser.navigate(url))


@pytest.mark.parametrize("blocked", ["captcha", "age_verification", "login_required", "access_denied", None])
def test_homepage_fallback_preserves_access_restrictions(monkeypatch, blocked):
    monkeypatch.setattr(crawlee_engine.asyncio, "sleep", AsyncMock())
    # 使用真实配送检查，首页即使已有正确邮编，访问限制也必须优先拦下。
    page = SimpleNamespace(
        url="https://www.amazon.com/",
        goto=AsyncMock(return_value=SimpleNamespace(status=200, headers={})),
        wait_for_selector=AsyncMock(),
        evaluate=AsyncMock(return_value={"blocked": blocked, "delivery": "New York 10001"}),
    )
    # 后台测试环境不安装浏览器依赖，只替换页面传输；配送和受限判定仍使用真实实现。
    monkeypatch.setattr(PlaywrightPageBrowser, "evaluate", page.evaluate)
    request = CollectionRequest(keyword="fixture")
    if blocked:
        with pytest.raises(CollectionBlocked) as captured:
            asyncio.run(crawlee_engine.initialize_market(page, request))
        result = navigation_failure(request, SimpleNamespace(original_error=captured.value), datetime.now(UTC))
        assert result.status == "blocked" and result.issues[0].code == blocked
        assert not result.delivery_verified and not result.products
    else:
        asyncio.run(crawlee_engine.initialize_market(page, request))
    assert page.goto.await_args.args == ("https://www.amazon.com/",)
    page.evaluate.assert_awaited_once()


@pytest.mark.parametrize("status,headers,host,code", [
    (503, {}, "www.amazon.com", "http_503"),
    (202, {"x-amzn-waf-action": "captcha"}, "www.amazon.com", "captcha"),
    (200, {}, "other.invalid", "unexpected_host"),
])
def test_homepage_navigation_failures_never_reach_postal_form(status, headers, host, code):
    page = SimpleNamespace(
        url=f"https://{host}/", goto=AsyncMock(return_value=SimpleNamespace(status=status, headers=headers)),
        evaluate=AsyncMock(),
    )
    request = CollectionRequest(keyword="fixture")
    with pytest.raises(RuntimeError) as captured:
        asyncio.run(crawlee_engine.initialize_market(page, request))
    result = navigation_failure(request, SimpleNamespace(original_error=captured.value), datetime.now(UTC))
    assert result.issues[0].code == code
    assert not result.delivery_verified and not result.products
    page.evaluate.assert_not_called()


def test_incremental_backup_excludes_private_queue_and_can_restore(tmp_path):
    spool, path = pending(tmp_path)
    destination = tmp_path / "remote"
    state = tmp_path / "private" / "backup"
    assert sync_backups(tmp_path / "batches", destination, state) == 1
    assert sync_backups(tmp_path / "batches", destination, state) == 0
    archive, = destination.glob("*.tar.gz")
    manifest = verify_backup(archive)
    assert len(manifest["files"]) == 1
    assert "credentials" not in str(manifest) and "queue" not in str(manifest)
    restore_backup(archive, tmp_path / "restored")
    assert (tmp_path / "restored" / path.name).read_bytes() == path.read_bytes()
    assert len(spool.rows("pending")) == 1


async def test_collector_serializes_verification_and_regular_heartbeats():
    from app.plugin.module_selection.collection.credentials import CollectorClient

    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def respond(request):
        data = json.loads(request.content)
        calls.append(data)
        if len(calls) == 1:
            entered.set()
            await release.wait()
        return httpx.Response(200)

    async with CollectorClient(ROOT, "fixture", transport=httpx.MockTransport(respond)) as client:
        url = "7/runs/11/heartbeat"
        frame = asyncio.create_task(client.post(url, json={"secret": {"state": "waiting"}}))
        await entered.wait()
        regular = asyncio.create_task(client.post(url, json={"token": "fixture"}))
        await asyncio.sleep(0)
        assert calls == [{"secret": {"state": "waiting"}}]
        release.set()
        await asyncio.gather(frame, regular)
    assert calls == [{"secret": {"state": "waiting"}}, {"token": "fixture"}]


@pytest.mark.parametrize("status,pages,assisted", [("failed", 1, False), ("partial", 0, False), ("failed", 0, True)])
async def test_existing_observation_or_assistance_prevents_worker_retry(monkeypatch, status, pages, assisted):
    request = CollectionRequest(keyword="fixture")
    first = CollectionResult(request=request, status=status, pages_collected=pages, assistance_requested=assisted)
    attempt = AsyncMock(return_value=first)
    monkeypatch.setattr(worker, "execute", attempt)
    async with httpx.AsyncClient() as client:
        assert await worker.execute_with_navigation_retry(client, "7/runs/11", "fixture", request, None) is first
    attempt.assert_awaited_once()
