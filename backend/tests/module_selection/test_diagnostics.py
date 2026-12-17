import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.plugin.module_selection.collection import service
from app.plugin.module_selection.collection.diagnostic_backup import restore_case, sync_diagnostics, verify_case
from app.plugin.module_selection.collection.diagnostics import CURRENT_DIAGNOSTICS, DiagnosticRecorder, safe_url
from app.plugin.module_selection.collection.schema import CollectionRequest


class SnapshotBrowser:
    navigation_info = {"requested_url": "https://www.amazon.com/dp/A000000001?token=do-not-store#private", "http_status": 200,
                       "redirects": ["https://www.amazon.com/checkpoint/continue?session=do-not-store"]}

    def __init__(self):
        self.evaluate = AsyncMock(return_value={"url": "https://www.amazon.com/checkpoint/continue?secret=do-not-store",
                                               "title": "Verification", "html": "<!doctype html><h1>I am human</h1>", "observed_asins": []})
        self.page = SimpleNamespace(screenshot=AsyncMock(return_value=b"\x89PNG\r\n\x1a\nfixture"), locator=lambda selector: selector)


async def test_market_failure_preserves_http_status_and_interaction_stage(tmp_path):
    browser = SnapshotBrowser()
    browser.navigation_info = {**browser.navigation_info, 'http_status': 202, 'interaction_stage': 'fill_postal_code'}
    reference = await DiagnosticRecorder(tmp_path, 1, 2, CollectionRequest(keyword='fixture')).capture(
        browser, stage='market_context', code='delivery_unverified', message='Fixture delivery failure')
    data = json.loads((tmp_path / reference / 'metadata.json').read_text(encoding='utf-8'))
    assert data['http_status'] == 202 and data['interaction_stage'] == 'fill_postal_code'


async def test_capture_has_reason_page_and_metadata_then_immutable_backup_restore(tmp_path):
    source, target = tmp_path / "diagnostics", tmp_path / "disk"
    recorder = DiagnosticRecorder(source, 4, 7, CollectionRequest(keyword="fixture"))
    browser = SnapshotBrowser()
    reference = await recorder.capture(browser, stage="detail", code="human_verification", message="Fixture verification",
                                       expected_asin="A000000001", actual_asin=None)
    case = source / reference
    assert {p.name for p in case.iterdir()} == {"metadata.json", "reason.md", "page.html", "page.png", "manifest.json"}
    metadata = json.loads((case / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["expected_asin"] == "A000000001" and metadata["actual_asin"] is None
    assert metadata["requested_url"] == "https://www.amazon.com/dp/A000000001"
    assert metadata["redirects"] == ["https://www.amazon.com/checkpoint/continue"]
    assert metadata["captured_at_beijing"].endswith("+08:00") and metadata["task_id"] == 4
    assert "do-not-store" not in (case / "metadata.json").read_text(encoding="utf-8")
    assert "假设" not in (case / "reason.md").read_text(encoding="utf-8")
    browser.page.screenshot.assert_awaited_once()
    assert await recorder.capture(browser, stage="detail", code="human_verification", message="Duplicate",
                                  expected_asin="A000000001") is None
    assert sync_diagnostics(source, target) == 1 and sync_diagnostics(source, target) == 0
    restored = restore_case(target / reference, tmp_path / "restored")
    assert (restored / "page.png").read_bytes() == (case / "page.png").read_bytes()
    with pytest.raises(ValueError, match="覆盖"):
        restore_case(case, restored)
    (target / reference / "page.html").write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="校验"):
        sync_diagnostics(source, target)


async def test_closed_page_and_missing_browser_still_preserve_failure_reason(tmp_path):
    recorder = DiagnosticRecorder(tmp_path, 1, 2, CollectionRequest(keyword="fixture"))
    browser = SnapshotBrowser()
    browser.evaluate.side_effect = RuntimeError("closed")
    browser.page.screenshot.side_effect = RuntimeError("closed")
    reference = await recorder.capture(browser, stage="browser", code="browser_failed", message="Fixture failure")
    metadata = json.loads((tmp_path / reference / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["capture_errors"] == ["html_RuntimeError", "screenshot_RuntimeError"]
    verify_case(tmp_path / reference)
    other = await recorder.capture(None, stage="market_context", code="no_browser", message="No browser")
    assert json.loads((tmp_path / other / "metadata.json").read_text(encoding="utf-8"))["capture_errors"] == ["browser_unavailable"]


async def test_disk_failure_does_not_mask_original_collection_error(tmp_path, monkeypatch):
    source = tmp_path / "not-a-directory"
    source.write_text("fixture", encoding="utf-8")
    recorder = DiagnosticRecorder(source, 1, 2, CollectionRequest(keyword="fixture"))
    marker = CURRENT_DIAGNOSTICS.set(recorder)
    browser = AsyncMock()
    monkeypatch.setattr(service, "verify_delivery", AsyncMock(side_effect=service.CollectionBlocked("human_verification", "Fixture verification")))
    try:
        result = await service.collect(CollectionRequest(keyword="fixture"), browser)
    finally:
        CURRENT_DIAGNOSTICS.reset(marker)
    assert result.status == "blocked" and result.issues[0].code == "human_verification"
    assert result.issues[0].diagnostic_ref is None


async def test_identity_missing_is_recorded_before_browser_changes(tmp_path, monkeypatch):
    browser = SnapshotBrowser()
    search = {"blocked": None, "delivery": "10001", "has_next": False,
              "cards": [{"asin": "A000000001", "title": "Fixture", "price_raw": "$12.30"}]}
    detail = {"blocked": None, "delivery": "10001", "detail": {"asin": None, "title": "Fixture"}}
    snapshot = {"url": "https://www.amazon.com/dp/A000000001", "title": "Fixture", "html": "<h1>Fixture</h1>", "observed_asins": []}
    browser.evaluate.side_effect = [search, detail, detail, detail, detail, snapshot]
    browser.navigate = AsyncMock()
    monkeypatch.setattr(service, "verify_delivery", AsyncMock(return_value="10001"))
    monkeypatch.setattr(service.asyncio, "sleep", AsyncMock())
    marker = CURRENT_DIAGNOSTICS.set(DiagnosticRecorder(tmp_path, 4, 8, CollectionRequest(keyword="fixture")))
    try:
        result = await service.collect(CollectionRequest(keyword="fixture"), browser)
    finally:
        CURRENT_DIAGNOSTICS.reset(marker)
    assert result.status == "partial" and result.issues[0].code == "detail_asin_missing"
    case = tmp_path / result.issues[0].diagnostic_ref
    assert json.loads((case / "metadata.json").read_text(encoding="utf-8"))["actual_asin"] is None
    assert CURRENT_DIAGNOSTICS.get() is None


async def test_detail_identity_waits_for_facts_table_without_renavigating(monkeypatch):
    request = CollectionRequest(keyword="fixture")
    asin = "B07FXYH9JL"
    search = {"blocked": None, "delivery": "10001", "has_next": False,
              "cards": [{"asin": asin, "title": "Fixture", "price_raw": "$12.30"}]}
    detail = {"blocked": None, "delivery": "10001", "detail": {"asin": None, "title": "Fixture"}}
    ready = {**detail, "detail": {**detail["detail"], "asin": asin}}
    browser = AsyncMock()
    browser.navigation_info = {}
    browser.evaluate.side_effect = [search, detail, detail, ready]
    monkeypatch.setattr(service, "verify_delivery", AsyncMock(return_value="10001"))
    monkeypatch.setattr(service.asyncio, "sleep", AsyncMock())

    result = await service.collect(request, browser)

    assert result.status == "completed" and not result.issues
    assert result.products[0].asin == asin
    assert result.products[0].detail_status == "completed"
    assert browser.navigate.await_count == 2
    assert browser.evaluate.await_count == 4


@pytest.mark.parametrize("url,expected", [
    ("https://user:password@example.invalid/a?token=secret#x", "https://example.invalid/a"),
    ("http://[::1]:8002/path?secret=x", "http://[::1]:8002/path"),
    ("javascript:alert(1)", None),
])
def test_url_scrubbing(url, expected):
    assert safe_url(url) == expected


async def test_backup_rejects_path_traversal_manifest(tmp_path):
    reference = await DiagnosticRecorder(tmp_path / "source", 1, 2, CollectionRequest(keyword="fixture")).capture(
        None, stage="browser", code="fixture", message="Fixture",
    )
    case = tmp_path / "source" / reference
    manifest = json.loads((case / "manifest.json").read_text(encoding="utf-8"))
    manifest["files"][0]["path"] = "../credentials.json"
    (case / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="路径"):
        sync_diagnostics(tmp_path / "source", tmp_path / "backup")


async def test_independent_diagnostics_only_write_expiring_redis_evidence(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from fakeredis import FakeRedis

    from app.plugin.module_selection.collection import diagnostic_cache
    from app.plugin.module_selection.collection.schema import CollectionRequest

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(diagnostic_cache, "capture_page_png", AsyncMock(return_value=b"png"))
    request = CollectionRequest(keyword="fixture")
    with FakeRedis() as redis:
        recorder = diagnostic_cache.CachedDiagnosticRecorder(redis, 1, 2, request)
        ref = await recorder.capture(
            object(), stage="browser", code="navigation_timeout", message="timeout", error=TimeoutError(),
        )
        key = diagnostic_cache.evidence_key(1, 2, "navigation_timeout")
        assert "/redis-" in ref
        assert diagnostic_cache.EVIDENCE_TTL == 86400
        assert 86398 <= redis.ttl(key) <= 86400
        assert diagnostic_cache.read_cached_evidence(redis, 1, 2)["image"] == "cG5n"
        redis.expire(key, 20)
        assert diagnostic_cache.read_cached_evidence(redis, 1, 2)["reference"] == ref
        assert 0 < redis.ttl(key) <= 20
        redis.expireat(key, 1)
        assert diagnostic_cache.read_cached_evidence(redis, 1, 2) is None
    assert list(tmp_path.iterdir()) == []


async def test_unavailable_diagnostic_redis_does_not_write_to_disk(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from redis.exceptions import ConnectionError

    from app.plugin.module_selection.collection.diagnostic_cache import CachedDiagnosticRecorder
    from app.plugin.module_selection.collection.schema import CollectionRequest

    monkeypatch.chdir(tmp_path)
    redis = Mock()
    redis.set.side_effect = ConnectionError()
    recorder = CachedDiagnosticRecorder(redis, 1, 2, CollectionRequest(keyword="fixture"))
    assert await recorder.capture(None, stage="browser", code="navigation_timeout", message="timeout") is None
    assert list(tmp_path.iterdir()) == []
