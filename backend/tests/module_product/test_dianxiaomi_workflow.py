from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import httpx
import pytest
from openai import APIStatusError, AuthenticationError

from app.plugin.infra.crawler.product_jobs.dianxiaomi_queue import ClaimBatch, ClaimQueue
from app.plugin.infra.crawler.product_jobs.service import JobRunner
from app.plugin.module_product.dianxiaomi import listing as listing_service
from app.plugin.infra.crawler.product_jobs.jit_warehouse import choose_jit_warehouse

from app.plugin.module_product.dianxiaomi_workflow import (
    ClaimShop,
    ListingIncomplete,
    ListingIssue,
    ListingPreparation,
    PageOperationFailed,
    PageResultUnknown,
    PendingListing,
    process_claim_batch,
    process_pending_batch,
)


FIRST = "https://detail.1688.com/offer/1.html"
SECOND = "https://detail.1688.com/offer/2.html"
ALI = ClaimShop("aliexpress_full", "ali-test")
COUPANG = ClaimShop("coupang", "coupang-test")


@pytest.mark.asyncio
async def test_queue_runs_started_batch_to_completion_after_switch_off(tmp_path):
    queue = ClaimQueue(tmp_path / "claim.db")
    request = ClaimBatch.model_validate({
        "source_urls": [FIRST + "?spm=one", FIRST],
        "shops": [{"platform": "aliexpress_full", "name": "测试目标", "draft_name": "测试目标"}],
    }).model_dump()
    first, _ = queue.submit("office", "test-first", request)
    same, replayed = queue.submit("office", "test-first", request)
    second, _ = queue.submit("office", "test-second", request)
    assert replayed and same["job_id"] == first["job_id"]

    async def adapter(payload, _identifier):
        assert payload["source_urls"] == [FIRST]
        queue.set_enabled(False)
        return {"items": [{"state": "claimed"}]}

    runner = JobRunner(queue, adapter)
    assert not await runner.run_once()
    queue.set_enabled(True)
    assert await runner.run_once()
    assert not await runner.run_once()
    assert queue.get("office", first["job_id"], result=True) == {"items": [{"state": "claimed"}]}
    assert queue.get("office", second["job_id"])["state"] == "queued"
    assert not ClaimQueue(tmp_path / "claim.db").overview("office")["enabled"]


@pytest.mark.asyncio
async def test_reuses_existing_claim_and_captures_once_for_remaining_shops():
    pages = AsyncMock()
    pages.find_claim.side_effect = ["existing", None, "claimed-coupang"]
    pages.find_capture.return_value = None
    pages.capture.return_value = "capture-1"

    results = await process_claim_batch(pages, [FIRST, FIRST], [ALI, COUPANG, ALI])

    pages.capture.assert_awaited_once_with(FIRST)
    pages.claim.assert_awaited_once_with("capture-1", COUPANG)
    assert [(row.shop, row.state, row.record_id) for row in results] == [
        (ALI, "existing", "existing"),
        (COUPANG, "claimed", "claimed-coupang"),
    ]


@pytest.mark.asyncio
async def test_recovers_ambiguous_claim_by_readback_and_continues_after_failure():
    pages = AsyncMock()
    pages.find_claim.side_effect = [None, None, "found-after-timeout", None, None, "next-ali", None]
    pages.find_capture.side_effect = ["capture-1", "capture-2"]
    pages.claim.side_effect = [PageResultUnknown(), PageOperationFailed(), None, PageResultUnknown()]

    results = await process_claim_batch(pages, [FIRST, SECOND], [ALI, COUPANG])

    pages.capture.assert_not_awaited()
    assert pages.claim.await_args_list == [
        call("capture-1", ALI),
        call("capture-1", COUPANG),
        call("capture-2", ALI),
        call("capture-2", COUPANG),
    ]
    assert [row.state for row in results] == ["claimed", "failed", "claimed", "check_required"]


@pytest.mark.asyncio
async def test_failed_precheck_leaves_that_shop_for_manual_reconciliation():
    pages = AsyncMock()
    pages.find_claim.side_effect = [PageResultUnknown(), None, "claimed-coupang"]
    pages.find_capture.return_value = "already-collected"

    results = await process_claim_batch(pages, [FIRST], [ALI, COUPANG])

    pages.capture.assert_not_awaited()
    pages.claim.assert_awaited_once_with("already-collected", COUPANG)
    assert [row.state for row in results] == ["check_required", "claimed"]


def pending_listing():
    return PendingListing.model_validate({
        "title": "Costume Accessory",
        "description": "Costume accessory.",
        "shipping_origin": "浙江省杭州市",
        "variants": [{"sku_code": "TEST-01", "name": "Silver", "supply_price_cny": 35, "stock": 5,
                      "package": {"weight_kg": 0.02}}],
        "images": [{"url": "https://img.alicdn.com/sample.png", "white_background": True}],
    })


@pytest.mark.parametrize(("origin", "expected"), [
    ("山东省青岛市", "杭州JIT库存"),
    ("广东省深圳市", "东莞JIT仓"),
    ("江西省赣州市", "东莞JIT仓"),
    ("四川省成都市", "成都JIT仓"),
    ("未知", None),
])
def test_jit_warehouse_is_selected_by_supplier_dispatch_location(origin, expected):
    assert choose_jit_warehouse(origin, ["杭州JIT库存", "东莞JIT仓", "成都JIT仓"]) == expected


async def test_preparation_omits_zero_stock_and_caps_supplier_quantity(monkeypatch):
    fixture = pending_listing().model_dump(mode="json")
    stocked = {**fixture["variants"][0], "stock": "1,250"}
    out_of_stock = {"sku_code": "TEST-02", "stock": "0", "package": {}}
    stocked["package"] = dict.fromkeys(listing_service.PACKAGE_LABELS, 1)
    images = [fixture["images"][0]["url"]]
    monkeypatch.setattr(listing_service, "listing_facts", AsyncMock(
        return_value=(fixture["title"], [stocked, out_of_stock], images, None, fixture["shipping_origin"]),
    ))
    output = listing_service.EnglishContent(
        title=fixture["title"], description=fixture["description"], variants=["Silver"],
        images=[listing_service.ImageReview(number=1, usable=True, reason="", white_background=True)],
    )
    render = AsyncMock(return_value=output)
    monkeypatch.setattr(listing_service, "english_content", render)
    result = await listing_service.prepare_batch(None, None, {FIRST: (1, False)})
    assert [(row["sku_code"], row["stock"]) for row in result[FIRST]["listing"]["variants"]] == [("TEST-01", 999)]
    assert result[FIRST]["listing"]["shipping_origin"] == "浙江省杭州市"
    render.assert_awaited_once_with(fixture["title"], ["Silver"], images)


async def test_listing_selection_filters_skus_and_their_property_images(monkeypatch):
    image_base = "https://img.alicdn.com/"
    snapshot = {
        "images": [image_base + "main.png"],
        "sku": {
            "variants": [
                {"sku_code": "TEST-01", "spec_key": "红", "price": "5", "available_quantity_raw": "6"},
                {"sku_code": "TEST-02", "spec_key": "蓝", "price": "5", "available_quantity_raw": None},
            ],
            "properties": [{"values": [
                {"name": "红", "imageUrl": image_base + "red.png"},
                {"name": "蓝", "imageUrl": image_base + "blue.png"},
            ]}],
        },
    }
    pool = SimpleNamespace(source_id="12345", source_url=FIRST, title="Example", snapshot=snapshot, is_deleted=False)
    monkeypatch.setattr(listing_service, "formal_product", AsyncMock(return_value=None))
    monkeypatch.setattr(listing_service, "listing_source_snapshot", AsyncMock(return_value=snapshot))
    db = SimpleNamespace(get=AsyncMock(return_value=pool))
    _, variants, images, _, _ = await listing_service.listing_facts(None, db, 1, True, ["TEST-01"])
    assert [(row["sku_code"], row["stock"]) for row in variants] == [("TEST-01", 6)]
    assert images == [image_base + "main.png", image_base + "red.png"]
    with pytest.raises(listing_service.CustomException, match="已失效"):
        await listing_service.listing_facts(None, db, 1, True, ["WRONG"])


@pytest.mark.parametrize("raw_stock,sku", [("0", None), (None, "TEST-01"), ("2.5", "TEST-01")])
async def test_preparation_cannot_list_without_known_positive_stock(monkeypatch, raw_stock, sku):
    fixture = pending_listing().model_dump(mode="json")
    row = {**fixture["variants"][0], "stock": raw_stock}
    monkeypatch.setattr(listing_service, "listing_facts", AsyncMock(
        return_value=(fixture["title"], [row], [fixture["images"][0]["url"]], None, None),
    ))
    render = AsyncMock()
    monkeypatch.setattr(listing_service, "english_content", render)
    result = await listing_service.prepare_batch(None, None, {FIRST: (1, False)})
    assert "listing" not in result[FIRST]
    assert any(issue["field"] == "1688 库存" and issue.get("sku") == sku for issue in result[FIRST]["issues"])
    render.assert_not_awaited()


async def test_pending_reuses_existing_record_without_opening_editor():
    pages = AsyncMock()
    pages.find_pending.return_value = "already-there"
    results = await process_pending_batch(pages, {FIRST: ListingPreparation()}, [ALI])
    assert (results[0].state, results[0].record_id) == ("pending_existing", "already-there")
    pages.find_claim.assert_not_awaited()
    pages.save_pending.assert_not_awaited()


async def test_pending_refresh_requires_the_expected_record_and_never_reclaims():
    pages = AsyncMock()
    pages.find_pending.side_effect = ["draft-1", "draft-1", "different-draft"]
    prepared = ListingPreparation(listing=pending_listing())

    updated = await process_pending_batch(
        pages, {FIRST: prepared}, [ALI], refresh_records={(FIRST, ALI): "draft-1"}
    )
    mismatched = await process_pending_batch(
        pages, {FIRST: prepared}, [ALI], refresh_records={(FIRST, ALI): "draft-1"}
    )

    assert (updated[0].state, updated[0].record_id) == ("pending", "draft-1")
    assert mismatched[0].state == "check_required"
    pages.save_existing_pending.assert_awaited_once_with(FIRST, ALI, prepared.listing, "draft-1")
    pages.find_claim.assert_not_awaited()
    pages.capture.assert_not_awaited()


async def test_listing_requires_shared_openai_configuration(monkeypatch):
    from app.plugin.module_product.capture.config import _CaptureSettings

    monkeypatch.setattr(listing_service, "capture_settings", lambda: _CaptureSettings(_env_file=None))
    monkeypatch.setattr(listing_service, "settings", SimpleNamespace(
        OPENAI_BASE_URL="", OPENAI_MODEL="", OPENAI_API_KEY="",
    ))
    client = AsyncMock()
    monkeypatch.setattr(listing_service, "AsyncOpenAI", client)
    with pytest.raises(listing_service.CustomException, match="刊登视觉模型未配置"):
        await listing_service.english_content("test", [], [])
    client.assert_not_called()


@pytest.mark.parametrize("failure,configure_backup,expected", [
    (None, True, None),
    ((429, "insufficient_quota"), True, None),
    ((429, "api_key_spend_limit_exceeded"), True, None),
    ((429, "insufficient_quota"), False, "请配置完整的 DeepSeek 备用模型"),
    ((429, "rate_limit_exceeded"), True, "AI 刊登资料生成失败"),
    ((401, "invalid_api_key"), True, "刊登 AI 授权失败"),
])
async def test_listing_switches_only_when_primary_quota_is_exhausted(
    monkeypatch, failure, configure_backup, expected,
):
    from app.plugin.module_product.capture.config import _CaptureSettings

    shared = SimpleNamespace(
        OPENAI_BASE_URL="https://primary.example", OPENAI_MODEL="primary", OPENAI_API_KEY="test-primary",
    )
    config = _CaptureSettings(
        _env_file=None, OPENAI_FALLBACK_BASE_URL="https://fallback.example",
        OPENAI_FALLBACK_MODEL="deepseek-flash",
        OPENAI_FALLBACK_API_KEY="test-fallback" if configure_backup else "",
    )
    monkeypatch.setattr(listing_service, "settings", shared)
    monkeypatch.setattr(listing_service, "capture_settings", lambda: config)
    output = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
        content='{"title":"Example","description":"Example","variants":["Silver"],'
                '"images":[{"number":1,"usable":true,"reason":"","white_background":true}]}',
    ))])
    primary, backup = AsyncMock(return_value=output), AsyncMock(return_value=output)
    if failure:
        status, code = failure
        error = AuthenticationError if status == 401 else APIStatusError
        primary.side_effect = error(
            "test response", response=httpx.Response(status, request=httpx.Request("POST", shared.OPENAI_BASE_URL)),
            body={"code": code},
        )

    def make_client(**options):
        request = primary if options["base_url"] == shared.OPENAI_BASE_URL else backup
        client = MagicMock()
        client.__aenter__.return_value = SimpleNamespace(chat=SimpleNamespace(
            completions=SimpleNamespace(create=request),
        ))
        return client

    monkeypatch.setattr(listing_service, "AsyncOpenAI", make_client)
    args = ("Example", ["Silver"], ["https://img.alicdn.com/sample.png"])
    if expected:
        with pytest.raises(listing_service.CustomException, match=expected):
            await listing_service.english_content(*args)
    else:
        assert (await listing_service.english_content(*args)).images[0].white_background
    primary.assert_awaited_once()
    if failure and not expected:
        backup.assert_awaited_once()
        assert backup.call_args.kwargs == {**primary.call_args.kwargs, "model": "deepseek-flash"}
    else:
        backup.assert_not_awaited()


async def test_old_queue_snapshot_reports_missing_stock_before_editing():
    pages = AsyncMock()
    pages.find_pending.return_value = None
    pages.find_claim.return_value = "claim-id"
    payload = pending_listing().model_dump(mode="json")
    del payload["variants"][0]["stock"]
    result = await process_pending_batch(pages, {FIRST: ListingPreparation(listing=PendingListing.model_validate(payload))}, [ALI])
    assert result[0].state == "missing_fields"
    assert [(issue["field"], issue["sku"]) for issue in result[0].issues] == [("1688 库存", "TEST-01")]
    pages.save_pending.assert_not_awaited()


async def test_pending_does_not_report_success_when_saved_fields_differ():
    pages = AsyncMock()
    pages.find_pending.side_effect = [None, ListingIncomplete(ListingIssue(field="PC端描述"))]
    pages.find_claim.return_value = "claim-id"
    results = await process_pending_batch(pages, {FIRST: ListingPreparation(listing=pending_listing())}, [ALI])
    assert results[0].state == "check_required"
    assert results[0].issues[0]["field"] == "PC端描述"


async def test_pending_missing_fields_are_reported_per_sku_and_next_product_continues():
    pages = AsyncMock()
    pages.find_pending.side_effect = [None, None, None]
    pages.find_claim.side_effect = ["claimed-1", "claimed-2"]
    listing = pending_listing()
    pages.save_pending.side_effect = ListingIncomplete(
        ListingIssue(field="材质", message="店小秘没有来源材质的对应选项")
    )
    results = await process_pending_batch(pages, {
        FIRST: ListingPreparation(issues=[ListingIssue(field="包装长（cm）", sku="TEST-01")]),
        SECOND: ListingPreparation(listing=listing),
    }, [ALI])
    assert [result.state for result in results] == ["missing_fields", "missing_fields"]
    assert results[0].issues[0]["sku"] == "TEST-01"
    assert results[1].issues[0]["field"] == "材质"
    pages.save_pending.assert_awaited_once_with(SECOND, ALI, listing)


@pytest.mark.parametrize("pending_id,expected", [("verified", "pending"), (None, "check_required")])
async def test_pending_rechecks_ambiguous_save_without_retrying(pending_id, expected):
    pages = AsyncMock()
    pages.find_pending.side_effect = [None, pending_id]
    pages.find_claim.return_value = "claimed"
    pages.save_pending.side_effect = PageResultUnknown()
    results = await process_pending_batch(pages, {FIRST: ListingPreparation(listing=pending_listing())}, [ALI])
    assert results[0].state == expected
    pages.save_pending.assert_awaited_once()
    assert pages.find_pending.await_count == 2


def test_retry_preserves_first_prepared_snapshot(tmp_path):
    queue = ClaimQueue(tmp_path / "claim.db")
    request = {"source_urls": [FIRST], "shops": [{"platform": "aliexpress_full", "name": "shop", "draft_name": "shop"}]}
    request["listings"] = {FIRST: ListingPreparation(listing=pending_listing()).model_dump(mode="json")}
    first, _ = queue.submit("office", "test-pending", request)
    replay, reused = queue.submit("office", "test-pending", {
        **request, "listings": {FIRST: {"issues": [{"field": "AI"}]}},
    })
    assert reused and first["job_id"] == replay["job_id"]
    assert first["to_pending"] and "listings" not in first
    queue.set_enabled(True)
    assert queue.claim()["request"]["listings"] == request["listings"]
