from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import httpx
import pytest
from openai import APIConnectionError, APIStatusError, APITimeoutError, AuthenticationError

from app.plugin.infra.crawler.product_jobs.dianxiaomi_queue import ClaimBatch, ClaimQueue
from app.plugin.infra.crawler.product_jobs.jit_warehouse import choose_jit_warehouse
from app.plugin.infra.crawler.product_jobs.service import JobRunner
from app.plugin.module_product.dianxiaomi import listing as listing_service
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


@pytest.mark.parametrize("package", [{}, {"weight_kg": 0.7, "length_cm": 4.2}])
async def test_preparation_omits_zero_stock_and_caps_supplier_quantity(monkeypatch, package):
    fixture = pending_listing().model_dump(mode="json")
    stocked = {**fixture["variants"][0], "stock": "1,250"}
    out_of_stock = {"sku_code": "TEST-02", "stock": "0", "package": {}}
    stocked["package"] = package
    images = [fixture["images"][0]["url"]]
    monkeypatch.setattr(listing_service, "listing_facts", AsyncMock(
        return_value=(fixture["title"], [stocked, out_of_stock], images, None, fixture["shipping_origin"], {"merchant_code": "OA-TEST"}),
    ))
    output = listing_service.EnglishContent(
        title=fixture["title"], description=fixture["description"], variants=["Silver"],
        images=[listing_service.ImageReview(number=1, usable=True, reason="", white_background=True, human_presence="none", has_chinese=False)],
    )
    render = AsyncMock(return_value=output)
    monkeypatch.setattr(listing_service, "english_content", render)
    result = await listing_service.prepare_batch(None, None, {FIRST: (1, False)})
    assert [(row["sku_code"], row["stock"]) for row in result[FIRST]["listing"]["variants"]] == [("TEST-01", 999)]
    assert result[FIRST]["listing"]["merchant_code"] == "OA-TEST"
    assert result[FIRST]["listing"]["shipping_origin"] == "浙江省杭州市"
    assert {key: value for key, value in result[FIRST]["listing"]["variants"][0]["package"].items()
            if value is not None} == package
    render.assert_awaited_once_with(fixture["title"], ["Silver"], images, redis=None)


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
    snapshot["detail_images"] = [image_base + f"detail{i}.jpg" for i in range(23)]
    pool = SimpleNamespace(code="OA-POOL", source_id="12345", source_url=FIRST, title="Example", snapshot=snapshot, is_deleted=False)
    monkeypatch.setattr(listing_service, "formal_product", AsyncMock(return_value=None))
    monkeypatch.setattr(listing_service, "listing_source_snapshot", AsyncMock(return_value=snapshot))
    db = SimpleNamespace(get=AsyncMock(return_value=pool))
    _, variants, images, _, _, archive = await listing_service.listing_facts(None, db, 1, True, ["TEST-01"])
    assert archive["merchant_code"] == "OA-POOL"
    assert archive["gallery_urls"] == [image_base + "main.png"]
    assert archive["detail_urls"] == snapshot["detail_images"]
    assert [(row["sku_code"], row["stock"]) for row in variants] == [("TEST-01", 6)]
    assert variants[0]["image"] == image_base + "red.png"
    assert images == [image_base + "main.png", image_base + "red.png"]
    with pytest.raises(listing_service.CustomException, match="已失效"):
        await listing_service.listing_facts(None, db, 1, True, ["WRONG"])


@pytest.mark.parametrize("initial,eligible", [
    ("hands_only", True), ("none", True), ("other", False), ("unknown", False),
])
async def test_render_uses_translated_image_without_second_model_call(monkeypatch, initial, eligible):
    region = listing_service.TextRegion(box=(10, 10, 900, 100), source="厘米", english="cm")
    photos = ["https://img.alicdn.com/hand.jpg", "https://img.alicdn.com/main.jpg"]
    first = listing_service.EnglishContent(title="Example", description="Example", variants=["Silver"], images=[
        listing_service.ImageReview(number=1, usable=True, reason="", white_background=True,
                                    human_presence=initial, has_chinese=True, text_regions=[region]),
        listing_service.ImageReview(number=2, usable=True, reason="", white_background=True, human_presence="none", has_chinese=False),
    ])
    model = AsyncMock(return_value=first)
    monkeypatch.setattr(listing_service, "english_content", model)
    monkeypatch.setattr(listing_service, "translate_image", AsyncMock(return_value="YWJj"))
    data = await listing_service.render_listing(("Source", [{"name": "银色", "image": photos[0]}], photos, None, None))
    assert data["images"][0]["usable"] and data["images"][0]["white_background"] is eligible
    model.assert_awaited_once()
    assert data["images"][0]["reason"] == "已替换为英文"
    assert data["images"][0]["translated_jpeg"] == "YWJj"
    assert data["images"][1]["white_background"]
    listing_service.translate_image.assert_awaited_once_with(photos[0], [region])


def test_image_text_translation_preserves_measurement_and_replaces_pixels():
    import base64
    from io import BytesIO

    from PIL import Image, ImageDraw

    from app.plugin.module_product.dianxiaomi.image_translation import replace_text, translated_text

    region = listing_service.TextRegion(box=(50, 100, 900, 400), source="18.5 厘米 / 12 毫米", english="18.5 厘米 / 12 mm")
    assert translated_text(region) == "18.5 cm / 12 mm"
    with pytest.raises(ValueError):
        translated_text(region.model_copy(update={"english": "185 mm / 12 mm"}))
    with pytest.raises(ValueError):
        translated_text(region.model_copy(update={"english": "18.5 in / 12 mm"}))
    with pytest.raises(ValueError):
        translated_text(region.model_copy(update={"source": "宽 12 mm", "english": "Width 12 cm"}))
    image = Image.new("RGB", (300, 160), "white")
    ImageDraw.Draw(image).rectangle((30, 20, 250, 50), fill="black")
    raw = BytesIO()
    image.save(raw, format="PNG")
    region = region.model_copy(update={"source": "长度", "english": "Length"})
    result = Image.open(BytesIO(base64.b64decode(replace_text(raw.getvalue(), [region]))))
    assert result.size == image.size
    assert sum(result.getpixel((x, 47))[0] > 240 for x in range(30, 250)) > 50


@pytest.mark.parametrize("raw_stock,sku", [("0", None), (None, "TEST-01"), ("2.5", "TEST-01")])
async def test_preparation_continues_without_inventing_stock(monkeypatch, raw_stock, sku):
    fixture = pending_listing().model_dump(mode="json")
    row = {**fixture["variants"][0], "stock": raw_stock}
    monkeypatch.setattr(listing_service, "listing_facts", AsyncMock(
        return_value=(fixture["title"], [row], [fixture["images"][0]["url"]], None, None, {"merchant_code": "OA-TEST"}),
    ))
    render = AsyncMock(return_value=listing_service.EnglishContent(
        title=fixture["title"], description=fixture["description"], variants=[], images=[],
    ))
    monkeypatch.setattr(listing_service, "english_content", render)
    result = await listing_service.prepare_batch(None, None, {FIRST: (1, False)})
    assert result[FIRST]["listing"]["variants"] == []
    assert any(issue["field"] == "1688 库存" and issue.get("sku") == sku for issue in result[FIRST]["issues"])
    render.assert_awaited_once()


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


async def test_refresh_updates_exact_claim_and_keeps_field_issues_after_save():
    pages = AsyncMock()
    pages.find_pending.side_effect = [None, "original"]
    pages.find_claim.return_value = "original"
    issue = ListingIssue(field="材质", message="没有匹配选项")
    pages.save_existing_claim.return_value = (issue.model_dump(),)
    listing = pending_listing()
    result = await process_pending_batch(
        pages, {FIRST: ListingPreparation(listing=listing)}, [ALI],
        refresh_records={(FIRST, ALI): "original"},
    )
    assert (result[0].state, result[0].record_id, result[0].issues) == ("pending", "original", (issue.model_dump(),))
    pages.save_existing_claim.assert_awaited_once_with(FIRST, ALI, listing, "original")
    pages.capture.assert_not_awaited()


async def test_form_keeps_filling_after_title_and_specs_fail():
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm

    page = MagicMock()
    page.keyboard.press = AsyncMock()
    form = ListingForm(page)
    field = MagicMock()
    field.count = AsyncMock(return_value=0)
    field.locator.return_value.fill = AsyncMock(side_effect=PageResultUnknown())
    form.field = MagicMock(return_value=field)
    form.category = AsyncMock()
    form.clear_custom_attributes = AsyncMock()
    form.fill_variants = AsyncMock(side_effect=ListingIncomplete(ListingIssue(field="供货价")))
    form.fill_description = AsyncMock()
    form.fill_primary = AsyncMock(return_value=None)
    form.fill_marketing = AsyncMock()
    form.fill_customs = AsyncMock(return_value={"税率代码": "fixture"})
    form.fill_compliance = AsyncMock(return_value={"欧盟责任人": "fixture"})
    customs, compliance = await form.fill(pending_listing())
    assert [issue.field for issue in form.issues] == ["产品标题", "供货价"]
    form.fill_description.assert_awaited_once()
    form.fill_marketing.assert_awaited_once()
    assert customs == {"税率代码": "fixture"}
    assert compliance == {"欧盟责任人": "fixture"}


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


@pytest.mark.parametrize("primary_base,proxy_url", [
    ("https://api.openai.com/v1", "http://proxy.example:7890"),
    ("https://api.openai.com/v1", ""),
    ("https://primary.example", "http://proxy.example:7890"),
])
@pytest.mark.parametrize("failure,configure_backup,expected", [
    (None, True, None),
    ("connect", True, None),
    ("offline", True, None),
    ("offline", False, "刊登 AI 连接失败"),
    ("timeout_then_success", True, None),
    ("timeout", True, None),
    ("timeout", False, "刊登 AI 请求超时"),
    ("timeout_notice_failure", True, None),
    ((429, "insufficient_quota"), True, None),
    ((429, "api_key_spend_limit_exceeded"), True, None),
    ((429, "insufficient_quota"), False, "请配置完整的 DeepSeek 备用模型"),
    ((429, "rate_limit_exceeded"), True, "刊登 AI 请求过于频繁"),
    ((401, "invalid_api_key"), True, "刊登 AI 授权失败"),
])
async def test_listing_retries_network_failures_and_uses_backup_for_network_or_quota_errors(
    monkeypatch, primary_base, proxy_url, failure, configure_backup, expected,
):
    from app.plugin.infra.integration import dingtalk_ai_notifications
    from app.plugin.module_product.capture.config import _CaptureSettings

    shared = SimpleNamespace(
        OPENAI_BASE_URL=primary_base, OPENAI_MODEL="primary", OPENAI_API_KEY="test-primary",
    )
    config = _CaptureSettings(
        _env_file=None, OPENAI_FALLBACK_BASE_URL="https://fallback.example",
        OPENAI_FALLBACK_MODEL="deepseek-flash",
        OPENAI_FALLBACK_API_KEY="test-fallback" if configure_backup else "",
        OPENAI_PROXY_URL=proxy_url,
    )
    monkeypatch.setattr(listing_service, "settings", shared)
    monkeypatch.setattr(listing_service, "capture_settings", lambda: config)
    output = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
        content='{"title":"Example","description":"Example","variants":["Silver"],'
                '"images":[{"number":1,"usable":true,"reason":"","white_background":true}]}',
    ))])
    primary, backup = AsyncMock(return_value=output), AsyncMock(return_value=output)
    network_failures = ("connect", "offline", "timeout_then_success", "timeout", "timeout_notice_failure")
    recovered_failures = ("connect", "timeout_then_success")
    if failure in network_failures:
        error_type = APITimeoutError if failure.startswith("timeout") else APIConnectionError
        network_error = error_type(request=httpx.Request("POST", shared.OPENAI_BASE_URL))
        primary.side_effect = [network_error, output if failure in recovered_failures else network_error]
    elif failure:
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

    transport = MagicMock()
    monkeypatch.setattr(listing_service.httpx, "AsyncClient", transport)
    sdk = MagicMock(side_effect=make_client)
    monkeypatch.setattr(listing_service, "AsyncOpenAI", sdk)
    called = MagicMock()
    group = AsyncMock()
    if failure == "timeout_notice_failure":
        group.side_effect = httpx.ConnectError("test notification failure")
    called.attach_mock(group, "notify")
    called.attach_mock(backup, "backup")
    monkeypatch.setenv(dingtalk_ai_notifications.GROUP_ENV, "fixture-group")
    monkeypatch.setattr(dingtalk_ai_notifications, "settings", SimpleNamespace(
        DINGTALK_APP_KEY="fixture-app", DINGTALK_APP_SECRET="fixture-secret",
    ))
    monkeypatch.setattr(dingtalk_ai_notifications, "DingtalkClient", lambda _: SimpleNamespace(send_ro_text_to_group=group))
    args = ("Example", ["Silver"], ["https://img.alicdn.com/sample.png"])
    if expected:
        with pytest.raises(listing_service.CustomException, match=expected):
            await listing_service.english_content(*args, redis=object())
    else:
        assert (await listing_service.english_content(*args, redis=object())).images[0].white_background
    assert primary.await_count == (2 if failure in network_failures else 1)
    if primary_base == "https://api.openai.com/v1":
        assert transport.call_count == 1
        assert transport.call_args.kwargs["proxy"] == (proxy_url or None)
        assert transport.call_args.kwargs["trust_env"] is False
        assert sdk.call_args_list[0].kwargs["http_client"] is transport.return_value
    else:
        transport.assert_not_called()
        assert "http_client" not in sdk.call_args_list[0].kwargs
    if failure and failure not in recovered_failures and not expected:
        backup.assert_awaited_once()
        assert "http_client" not in sdk.call_args_list[1].kwargs
        assert backup.call_args.kwargs == {**primary.call_args.kwargs, "model": "deepseek-flash"}
        group.assert_awaited_once()
        assert group.call_args.kwargs["conversation_id"] == "fixture-group"
        assert group.call_args.kwargs["credentials"] == ("fixture-app", "fixture-secret")
        assert [event[0] for event in called.mock_calls] == ["notify", "backup"]
    else:
        backup.assert_not_awaited()
        group.assert_not_awaited()


async def test_old_queue_snapshot_reports_missing_stock_and_still_attempts_save():
    pages = AsyncMock()
    pages.find_pending.side_effect = [None, "pending-id"]
    pages.find_claim.return_value = "claim-id"
    pages.save_pending.return_value = ()
    payload = pending_listing().model_dump(mode="json")
    del payload["variants"][0]["stock"]
    result = await process_pending_batch(pages, {FIRST: ListingPreparation(listing=PendingListing.model_validate(payload))}, [ALI])
    assert result[0].state == "pending"
    assert [(issue["field"], issue["sku"]) for issue in result[0].issues] == [("1688 库存", "TEST-01")]
    pages.save_pending.assert_awaited_once()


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


def test_listing_issue_history_survives_queue_cleanup(tmp_path):
    queue = ClaimQueue(tmp_path / "claim.db")
    queue.set_enabled(True)
    request = {"source_urls": [FIRST], "shops": [{"platform": "aliexpress_full", "name": "shop", "draft_name": "shop"}]}
    for state, category in (("pending", "测试类目"), ("missing_fields", None)):
        job, _ = queue.submit("office", "test-" + state, request)
        assert queue.claim()["job_id"] == job["job_id"]
        queue.finish(job["job_id"], "succeeded", result={"items": [{
            "shop": {"platform": "aliexpress_full", "shop_id": "shop"},
            "state": state, "category": category, "source_url": FIRST,
            "issues": [{"field": "材质", "message": "来源不明确"}, {"field": "重量", "sku": "TEST-01"}],
        }]})
    queue.clock = lambda: 10**11
    queue.maintain()
    with queue.connection() as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
        rows = db.execute("SELECT * FROM listing_field_issues ORDER BY rowid").fetchall()
        assert len(rows) == 4
        assert (rows[0]["platform"], rows[0]["category"], rows[0]["reason"]) == ("aliexpress_full", "测试类目", "来源不明确")
        assert rows[1]["sku"] == "TEST-01"
        assert rows[3]["category"] == "未获取" and rows[3]["reason"] == "未提供具体原因"


@pytest.mark.parametrize("options, expected", [(["NONE", "GO"], "GO"), (["NONE"], "NONE"), (["GO"], "GO"), ([], "NONE(AE存量)*******(None)")])
async def test_brand_exact_priority(options, expected):
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm

    page = MagicMock()
    page.keyboard.press = AsyncMock()
    form = ListingForm(page)
    field = MagicMock()
    form.field = MagicMock(return_value=field)
    field.count = AsyncMock(return_value=1)
    selector = field.locator.return_value
    selector.count = AsyncMock(return_value=1)
    selector.click = AsyncMock()
    selector.locator.return_value.all_inner_texts = AsyncMock(return_value=[])
    selector.locator.return_value.count = AsyncMock(return_value=0)
    clicked = []

    sync = field.get_by_text.return_value
    sync.count = AsyncMock(return_value=0)

    def filter_options(*, has_text):
        matches = [x for x in ["NONE(AE存量)*******(None)", "GOLF", *options] if has_text.search(x)]
        choices = MagicMock()
        choices.first.wait_for = AsyncMock()
        choices.count = AsyncMock(return_value=len(matches))
        choices.inner_text = AsyncMock(return_value=next(iter(matches), ""))
        choices.click = AsyncMock(side_effect=lambda: clicked.extend(matches))
        return choices

    form.options.filter.side_effect = filter_options
    await form.attempt("品牌", form.choose_brand, "品牌", allow_sync=True)
    assert clicked == ([expected] if expected else [])
    assert bool(form.issues) == (expected is None)


def test_package_error_keeps_sku_only_for_aligned_rows():
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm

    form = ListingForm(MagicMock())
    form.package_codes = ["TEST-01", "TEST-02"]
    issues = form.package_issues([[], ["长", "高"]])
    assert len(issues) == 1 and issues[0].sku == "TEST-02" and "长、高" in issues[0].message
    assert form.package_issues([["宽"]])[0].sku is None


async def test_dimension_validation_keeps_other_errors():
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm

    page = MagicMock()
    form = ListingForm(page)
    form.package_codes = ["TEST-01", "TEST-02"]
    errors = AsyncMock()
    errors.evaluate_all.return_value = [["", "请输入完整的包装尺寸"]] * 2 + [["品牌", "请选择产品属性"]]
    page.locator.return_value.filter.return_value.evaluate_all = AsyncMock(return_value=[["长"], ["宽", "高"]])
    issues = await form.validation_issues(errors)
    assert [(i.field, i.sku) for i in issues] == [("包装尺寸", "TEST-01"), ("包装尺寸", "TEST-02"), ("品牌", None)]


async def test_detail_uses_images_without_intro():
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm

    form = ListingForm(MagicMock())
    body = AsyncMock()
    form.description = lambda: body
    listing = SimpleNamespace(description="intro", localized_images=True, variants=[], images=[SimpleNamespace(url="https://example.org/image", translated_jpeg=None)])
    body.evaluate.side_effect = ["<p><img></p>", None]
    await form.fill_description(listing)
    assert body.evaluate.await_args_list[0].args[1] == ["https://example.org/image"]
    assert body.evaluate.await_args_list[1].args[1] == "<p><img></p>"
    body.fill.assert_not_awaited()
    assert form.saved_images["description"] == ["https://example.org/image"]


async def test_white_image_dialog_uses_add():
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm

    page, slot = MagicMock(), MagicMock()
    slot.locator.return_value.hover = AsyncMock()
    page.get_by_text.return_value.filter.return_value.click = AsyncMock()
    dialog = page.locator.return_value.filter.return_value
    dialog.locator.return_value.fill = AsyncMock()
    dialog.get_by_role.return_value.click = AsyncMock()
    dialog.wait_for = AsyncMock()
    dialog.count = AsyncMock(return_value=0)
    await ListingForm(page).add_white_image(slot, "image")
    slot.locator.return_value.hover.assert_awaited_once()
    dialog.get_by_role.assert_called_once_with("button", name="添加", exact=True)


@pytest.mark.parametrize("existing", ["", "12"])
async def test_placeholder_only_after_required_dimensions_and_empty_inputs(existing):
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm

    form = ListingForm(MagicMock())
    row = MagicMock()
    boxes = [AsyncMock() for _ in range(3)]
    for box, value in zip(boxes, [existing, "", ""], strict=True):
        box.input_value.return_value = value
    row.locator.side_effect = boxes
    form.empty_packages = {"TEST-01": row}
    form.package_codes = ["TEST-01"]
    form.save = AsyncMock(side_effect=[ListingIncomplete(*form.package_issues([["长", "宽", "高"]])), None])
    if existing:
        with pytest.raises(ListingIncomplete):
            await form.save_with_dimensions("保存")
        for box in boxes:
            box.fill.assert_not_awaited()
        form.save.assert_awaited_once()
    else:
        await form.save_with_dimensions("保存")
        assert form.save.await_count == 2
        for box in boxes:
            box.fill.assert_awaited_once_with("999")
        assert "占位" in form.issues[0].message


async def test_dimensions_do_not_retry_unknown_save():
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm

    form = ListingForm(MagicMock())
    form.save = AsyncMock(side_effect=PageResultUnknown())
    with pytest.raises(PageResultUnknown):
        await form.save_with_dimensions("保存")
    form.save.assert_awaited_once()


@pytest.mark.asyncio
async def test_delayed_capture_and_claim_readbacks_never_repeat_writes(monkeypatch, caplog):
    from app.plugin.infra.crawler.product_jobs import dianxiaomi_page as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    page = AsyncMock()
    page.find_capture.side_effect = [None, None, PageResultUnknown(), FIRST]
    page.find_claim.side_effect = [None, None, PageResultUnknown(), "found"]
    page.claim.side_effect = PageResultUnknown("确认超时")
    traced = dx.TracedPages(page, "test")
    row, = await process_claim_batch(traced, [FIRST], [ALI])
    assert row.record_id == "found" and row.state == "claimed"
    page.claim.assert_awaited_once_with(FIRST, ALI)
    page.capture.assert_awaited_once_with(FIRST)
    assert "step=采集后回查 attempt=3" in caplog.text and "elapsed_ms=" in caplog.text


@pytest.mark.asyncio
async def test_claim_exhaustion_keeps_notice_and_stage(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import dianxiaomi_page as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    page = AsyncMock()
    page.find_capture.return_value = FIRST
    page.find_claim.return_value = None
    page.claim.side_effect = PageResultUnknown("失败 https://example.org/?secret")
    traced = dx.TracedPages(page, "test")
    row, = await process_claim_batch(traced, [FIRST], [ALI])
    issues = traced.output(row)["issues"]
    assert row.state == "check_required" and page.find_claim.await_count == 4
    assert [issue["field"] for issue in issues] == ["认领提交", "认领后回查"]
    assert "secret" not in str(issues)
    page.claim.assert_awaited_once()


@pytest.mark.asyncio
async def test_reuse_only_never_creates_capture(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import dianxiaomi_page as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    page = AsyncMock()
    page.find_claim.return_value = page.find_capture.return_value = None
    traced = dx.TracedPages(page, "test", reuse_only=True)
    row, = await process_claim_batch(traced, [FIRST], [ALI])
    assert traced.output(row)["issues"][0]["field"] == "通用采集箱查询"
    page.capture.assert_not_awaited()
    page.claim.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_sku_reviews_are_separate_and_keep_rejection_reason(monkeypatch):
    urls = [f"https://img.alicdn.com/{i}.jpg" for i in range(23)]
    data = {"title": "Test", "images": [{"url": u, "usable": True} for u in urls[:16]],
            "variants": [{"image": u, "sku_code": str(i)} for i, u in enumerate(urls[15:])]}
    async def review(facts, **kwargs):
        return {"images": [{"url": u, "usable": u != urls[-1], "reason": "水印"} for u in facts[2]]}

    render = AsyncMock(side_effect=review)
    monkeypatch.setattr(listing_service, "render_listing", render)
    issues = []
    await listing_service.review_variant_images(data, issues)
    assert render.await_count == 2 and len(data["images"]) == 16
    assert [v["url"] for v in data["sku_images"]] == urls[16:22]
    assert [(i.sku, i.message) for i in issues] == [("7", "水印")]


@pytest.mark.asyncio
async def test_primary_waits_for_preview_but_does_not_accept_second_picture(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    form = dx.ListingForm(MagicMock())
    form.image_previews = AsyncMock(side_effect=[[], ["wrong", "right"], ["right"]])
    assert await form.wait_image(None, "right", first=True)
    assert form.image_previews.await_count == 3
    form.image_previews = AsyncMock(return_value=["wrong", "right"])
    assert not await form.wait_image(None, "right", first=True)


@pytest.mark.parametrize("orientation,box", [
    ("vertical", (425, 100, 575, 900)),
    ("horizontal", (100, 425, 900, 575)),
])
def test_chinese_label_on_contrasting_background(orientation, box):
    import base64
    from io import BytesIO
    from PIL import Image, ImageDraw
    from app.plugin.module_product.dianxiaomi.image_translation import replace_text

    image = Image.new("RGB", (1000, 1000), "black")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 500, 999), fill="red")
    draw.rectangle((20, 30, 80, 60), fill="white")
    raw = BytesIO()
    image.save(raw, format="PNG")
    region = listing_service.TextRegion(box=box, source="空心", english="Hollow", orientation=orientation)
    numbers = listing_service.TextRegion(box=(20, 30, 80, 60), source="13cm", english="wrong")
    result = Image.open(BytesIO(base64.b64decode(replace_text(raw.getvalue(), [region, numbers]))))
    assert min(result.getpixel((50, 45))) > 240
    assert result.getpixel((200, 200))[0] > 240 and max(result.getpixel((800, 200))) < 10
    ink = result.crop(box).getchannel("G").point(lambda x: 255 if x > 200 else 0).getbbox()
    assert ink
    assert (ink[3] - ink[1] > ink[2] - ink[0]) == (orientation == "vertical")
    with pytest.raises(ValueError, match="mixed text region"):
        replace_text(raw.getvalue(), [region.model_copy(update={"source": "空心13cm/5.11in"})])


@pytest.mark.asyncio
async def test_existing_pending_waits_for_saved_category(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    form = dx.ListingForm(MagicMock())
    form.keep_category = True
    selected = AsyncMock()
    form.category_selection = MagicMock(return_value=selected)
    field = MagicMock()
    form.field = MagicMock(return_value=field)
    monkeypatch.setattr(dx, "expect", lambda locator: AsyncMock())
    await form.category()
    selected.wait_for.assert_awaited_once()
    field.get_by_text.assert_not_called()


@pytest.mark.asyncio
async def test_image_only_validation_ignores_inferred_variants_but_checks_numbers(monkeypatch):
    import json

    monkeypatch.setattr(listing_service, "settings", SimpleNamespace(
        OPENAI_BASE_URL="https://example.org", OPENAI_MODEL="test", OPENAI_API_KEY="fixture",
    ))
    client = MagicMock()
    request = AsyncMock()
    client.__aenter__.return_value.chat.completions.create = request
    monkeypatch.setattr(listing_service, "AsyncOpenAI", lambda **kwargs: client)
    doc = {"variants": ["extra"], "images": [
        {"number": 1, "usable": True, "has_chinese": False, "reason": "ok"}
    ]}
    for number in (1, 2):
        doc["images"][0]["number"] = number
        request.return_value = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=json.dumps(doc))
        )])
        args = ("Test", [], ["https://img.alicdn.com/test.jpg"])
        if number == 1:
            result = await listing_service.english_content(*args, image_only=True)
            assert result.variants == [] and result.images[0].usable
        else:
            with pytest.raises(listing_service.CustomException):
                await listing_service.english_content(*args, image_only=True)
        with pytest.raises(listing_service.CustomException):
            await listing_service.english_content(*args)


@pytest.mark.asyncio
async def test_stock_grid_waits_for_codes_and_stable_header(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    form = dx.ListingForm(MagicMock())
    table = form.page.get_by_text.return_value.first.locator.return_value
    rows = table.locator.return_value.filter.return_value
    rows.locator.return_value.evaluate_all = AsyncMock(side_effect=[[""], ["A", "B"], ["A", "B"], ["A", "B"]])
    form.stock_column = AsyncMock(side_effect=[4, 6, 6])
    variants = [SimpleNamespace(sku_code=x) for x in ("A", "B")]
    assert await form.ready_stock_grid(variants) == (rows, ["A", "B"], 6)
    rows.locator.return_value.evaluate_all = AsyncMock(return_value=["A", "C"])
    with pytest.raises(PageResultUnknown, match="未稳定"):
        await form.ready_stock_grid(variants)


@pytest.mark.asyncio
async def test_readback_retries_with_original_expectations_only(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    page = dx.AliexpressPendingPages(MagicMock(), {})
    expected = object()
    page.pending_fields[FIRST, ALI] = expected
    page._read_pending = AsyncMock(side_effect=[PageResultUnknown(), PageResultUnknown(), "original"])
    assert await page.find_pending(FIRST, ALI) == "original"
    assert page._read_pending.await_args_list == [call(FIRST, ALI, expected)] * 3
    page.pending_fields[FIRST, ALI] = expected
    page._read_pending = AsyncMock(side_effect=ListingIncomplete(ListingIssue(field="库存")))
    with pytest.raises(ListingIncomplete):
        await page.find_pending(FIRST, ALI)
    page._read_pending.assert_awaited_once()


@pytest.mark.asyncio
async def test_recheck_preserves_failure_history_and_requires_same_record(tmp_path):
    queue = ClaimQueue(tmp_path / "recheck.db")
    request = {"source_urls": [FIRST], "shops": [{"platform": ALI.platform, "name": ALI.shop_id}],
               "listings": {FIRST: {"listing": pending_listing().model_dump()}}}
    meta, _ = queue.submit("office", "recheck-task", request)
    job = meta["job_id"]
    queue.set_enabled(True)
    queue.claim()
    result = {"items": [{"source_url": FIRST, "shop": vars(ALI), "record_id": "original",
                         "state": "check_required", "issues": [{"field": "保存后回查", "message": "超时"}]}]}
    queue.finish(job, "succeeded", result=result)
    with pytest.raises(ValueError):
        await queue.recheck_pending("office", job, AsyncMock(return_value="wrong"))
    assert queue.get("office", job, result=True) == result
    await queue.recheck_pending("office", job, AsyncMock(return_value="original"))
    assert queue.get("office", job, result=True)["items"][0]["state"] == "pending"
    with queue.connection() as db:
        assert db.execute("SELECT reason FROM listing_field_issues").fetchone()[0] == "超时"
    with pytest.raises(ValueError):
        await queue.recheck_pending("office", job, AsyncMock(return_value="original"))


async def test_brand_sync_retry_once():
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm

    page = MagicMock()
    page.locator.return_value.filter.return_value.first.wait_for = AsyncMock()
    form = ListingForm(page)
    form.field = MagicMock()
    sync = form.field.return_value.get_by_text.return_value
    sync.count = AsyncMock(return_value=1)
    sync.click = AsyncMock()
    form.choose = AsyncMock(side_effect=[False, False, True])
    assert await form.choose_brand("品牌", allow_sync=True)
    sync.click.assert_awaited_once()
    assert [call.args[1] for call in form.choose.await_args_list] == ["GO", "NONE", "GO"]


@pytest.mark.parametrize("supply", [None, "电池供电", "USB供电"])
async def test_manual_power_supply(supply):
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm

    form = ListingForm(MagicMock())
    form.field = MagicMock()
    form.field.return_value.count = AsyncMock(return_value=1)
    form.field.return_value.wait_for = AsyncMock()
    form.choose = AsyncMock(return_value=True)
    await form.fill_power(supply)
    assert [c.args for c in form.choose.await_args_list] == [
        ("是否带电", "是" if supply else "否"), ("电源方式", supply or "无电源"),
    ]


@pytest.mark.parametrize("category,expected", [
    ("阴茎增大(Pumps & Enlargers)", True), ("Pumps & Enlargers（阴茎增大）", True),
    ("Penis Pump(阴茎泵)", False), ("肛塞(Anal Plug)", False), ("", False),
])
async def test_listing_category_scope(category, expected):
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm

    form = ListingForm(MagicMock())
    form.field = MagicMock()
    form.field.return_value.count = AsyncMock(return_value=1)
    form.category_selection = MagicMock()
    form.category_selection.return_value.all_inner_texts = AsyncMock(return_value=[category])
    form.attempt = AsyncMock()
    listing = pending_listing()
    assert listing.power_supply is None
    await form.fill(listing)
    calls = {call.args[0]: call for call in form.attempt.await_args_list}
    assert calls["品牌(Brand Name)"].kwargs["allow_sync"] is expected
    assert calls["带电及电源方式"].args[2] is None
    for field in ("高关注化学品", "产地（国家或地区）", "是否性暗示"):
        assert (field in calls) is expected


@pytest.mark.parametrize("error,reason", [
    (ValueError("missing text coordinates"), "模型未返回文字坐标"),
    (ValueError("mixed text region"), "单独定位中文"),
    (ValueError("translation does not fit the text region"), "放不下英文"),
    (httpx.ReadTimeout("private"), "下载超时"),
    (httpx.HTTPStatusError("private", request=httpx.Request("GET", "https://example.org"),
                           response=httpx.Response(403)), "HTTP 403"),
    (OSError("private"), "读取或编码失败"),
])
def test_image_failure_reason(error, reason):
    message = listing_service._image_failure_reason(error)
    assert reason in message and "private" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["mixed", "timeout", "download"])
async def test_image_failure_preserves_original_and_continues(monkeypatch, failure):
    service = listing_service
    url = "https://img.alicdn.com/sku.jpg"
    region = service.TextRegion(box=(20, 10, 150, 55), source="长", english="Length")
    output = service.EnglishContent(title="Example", description="Example", variants=["Small"], images=[
        service.ImageReview(number=1, usable=True, reason="", has_chinese=True, text_regions=[region]),
    ])
    model = AsyncMock(return_value=output)
    monkeypatch.setattr(service, "english_content", model)
    edit = AsyncMock(side_effect={
        "mixed": ValueError("mixed text region"),
        "timeout": httpx.ReadTimeout("private"),
        "download": httpx.ConnectError("private"),
    }[failure])
    monkeypatch.setattr(service, "translate_image", edit)
    monkeypatch.setattr(service, "load_ai_notification_config", lambda **kw: object())
    notice = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(service, "send_ai_group_notice", notice)
    variant = {"name": "小", "image": url, "sku_code": "SKU-1"}
    data = await service.render_listing(("Example", [variant], [url], None, None))
    issues = []
    await service.review_variant_images(data, issues)
    image, = data["images"]
    assert image["usable"] and image["url"] == url and "translated_jpeg" not in image
    assert issues[0].sku == "SKU-1" and "保留原图" in issues[0].message
    notice.assert_awaited_once()
    assert "SKU-1" in notice.await_args.args[-1] and url not in notice.await_args.args[-1]
    model.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [True, False])
async def test_sku_retry_skips_late_preview_but_not_existing_image(monkeypatch, late):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    form = dx.ListingForm(MagicMock())
    form.page.keyboard.press = AsyncMock()
    issue = ListingIssue(field="规格图", sku="SKU-1", message="提交文件失败")
    form.image_previews = AsyncMock(side_effect=[["https://old"], ["https://new" if late else "https://old"]])
    form.upload_image = AsyncMock(side_effect=[ListingIncomplete(issue), "https://new"])
    assert await form.upload_sku_image(None, None, issue) == "https://new"
    assert form.upload_image.await_count == (1 if late else 2)


@pytest.mark.asyncio
async def test_upload_failure_records_both_stages(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    form = dx.ListingForm(MagicMock())
    form.page.keyboard.press = AsyncMock()
    form.image_previews = AsyncMock(return_value=[])
    scope = MagicMock()
    scope.locator.return_value.count = AsyncMock(return_value=1)
    scope.locator.return_value.set_input_files = AsyncMock(side_effect=dx.BrowserError("private"))
    issue = ListingIssue(field="规格图", sku="SKU-1")
    with pytest.raises(ListingIncomplete) as error:
        await form.upload_sku_image(scope, SimpleNamespace(translated_jpeg="YWJj"), issue)
    assert scope.locator.return_value.set_input_files.await_count == 2
    message = error.value.issues[0].message
    assert "第1次：提交文件" in message and "第2次：提交文件" in message and "private" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("existing,matched", [(True, True), (False, True), (False, False)])
async def test_repair_empty_slot_only(monkeypatch, existing, matched):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    form = dx.ListingForm(MagicMock())
    names = form.page.locator.return_value
    names.evaluate_all = AsyncMock(return_value=["M" if matched else "L"])
    names.nth.return_value.input_value = AsyncMock(return_value="M")
    names.nth.return_value.locator.return_value.scroll_into_view_if_needed = AsyncMock()
    form.image_previews = AsyncMock(return_value=["https://keep"] if existing else [])
    form.ready_stock_grid = AsyncMock(return_value=(None, ["SKU-1"], 0))
    form.save = AsyncMock()
    form.upload_sku_image = AsyncMock(return_value="https://uploaded")
    listing = SimpleNamespace(images=[], sku_images=[SimpleNamespace(url="https://img")],
                              variants=[SimpleNamespace(image="https://img", name="M", sku_code="SKU-1")])
    saved = {}
    assert await form.repair_missing_images(listing, saved) == (matched and not existing)
    if matched and not existing:
        form.save.assert_awaited_once_with("保存")
        assert saved["variants"]["SKU-1"] == "https://uploaded"
    else:
        form.upload_sku_image.assert_not_awaited()
        form.save.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_sku_request_reports_http_stage_without_url(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    form = dx.ListingForm(MagicMock())
    form.page.keyboard.press = AsyncMock()
    form.image_previews = AsyncMock(return_value=[])
    issue = ListingIssue(field="规格图", sku="SKU-1", message="预览超时")

    async def upload(*args):
        observe = form.page.on.call_args.args[1]
        observe(SimpleNamespace(status=403, request=SimpleNamespace(method="PUT"),
                                url="https://album-cos.dianxiaomi.com/test?private"))
        raise ListingIncomplete(issue)

    form.upload_image = upload
    with pytest.raises(ListingIncomplete) as exc:
        await form.upload_sku_image(None, None, issue)
    message = exc.value.issues[0].message
    assert "上传图片文件：HTTP 403" in message and "private" not in message
    assert form.page.remove_listener.call_count == 2


@pytest.mark.asyncio
async def test_after_repair_read_timeout_does_not_repeat_write(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    pages = dx.AliexpressPendingPages(MagicMock(), {ALI: "shop"})
    pages._find_claim = AsyncMock(return_value="original")
    pages.open_editor = AsyncMock(side_effect=[AsyncMock(), AsyncMock(), AsyncMock()])
    form = MagicMock()
    form.verify_identity = AsyncMock()
    form.repair_missing_images = AsyncMock(return_value=True)
    form.verify_saved = AsyncMock(side_effect=[PageResultUnknown(), None])
    monkeypatch.setattr(dx, "ListingForm", MagicMock(return_value=form))
    saved = {"record_id": "original", "repair_allowed": True}
    pages.pending_fields[FIRST, ALI] = (MagicMock(), "", {}, {}, {}, saved)
    assert await pages.find_pending(FIRST, ALI) == "original"
    form.repair_missing_images.assert_awaited_once()
    assert form.verify_saved.await_count == 2 and pages.open_editor.await_count == 3
    pages.pending_fields[FIRST, ALI] = (MagicMock(), "", {}, {}, {}, dict(saved, repair_allowed=True))
    pages._find_claim.return_value = "different"
    with pytest.raises(PageResultUnknown):
        await pages.find_pending(FIRST, ALI)
    form.repair_missing_images.assert_awaited_once()


@pytest.mark.parametrize("vertical", [False, True])
def test_translation_expands_into_free_space_and_stops_at_existing_marks(vertical):
    import base64
    from io import BytesIO
    from PIL import Image, ImageDraw
    from app.plugin.module_product.dianxiaomi.image_translation import replace_text

    image = Image.new("RGB", (1000, 1000), "black")
    draw = ImageDraw.Draw(image)
    draw.rectangle((480, 480, 519, 519), fill="white")
    draw.rectangle((525, 460, 530, 550), fill="white")
    if vertical:
        image = image.transpose(Image.Transpose.TRANSPOSE)
    raw = BytesIO()
    image.save(raw, format="PNG")
    region = listing_service.TextRegion(box=(480, 480, 520, 520), source="防水", english="Waterproof",
                                        orientation="vertical" if vertical else "horizontal")
    result = Image.open(BytesIO(base64.b64decode(replace_text(raw.getvalue(), [region]))))
    if vertical:
        result = result.transpose(Image.Transpose.TRANSPOSE)
    assert result.crop((200, 480, 475, 520)).convert("L").getextrema()[1] > 200
    assert min(result.getpixel((527, 500))) > 240
    assert result.crop((540, 480, 850, 520)).convert("L").getextrema()[1] < 15


@pytest.mark.parametrize("vertical", [False, True])
def test_translation_can_overlap_decoration_but_not_other_labels(vertical):
    from PIL import Image, ImageDraw
    from app.plugin.module_product.dianxiaomi.image_translation import _layout_space

    image = Image.new("RGB", (200, 200), "black")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 44, 199), fill="red")
    draw.rectangle((155, 0, 199, 199), fill="blue")
    other = (175, 80, 195, 120)
    if vertical:
        image = image.transpose(Image.Transpose.TRANSPOSE)
        other = (80, 175, 120, 195)
    clear, limits = _layout_space(image, (80, 80, 120, 120), (0, 0, 0), vertical, [other])
    assert clear == (33, 33)
    assert limits == (80, 53)


@pytest.mark.parametrize("vertical", [False, True])
def test_render_spends_small_overlap_budget_on_decoration(vertical):
    import base64
    from io import BytesIO
    from PIL import Image, ImageDraw, ImageFont
    from app.plugin.module_product.dianxiaomi.image_translation import replace_text

    image = Image.new("RGB", (1000, 1000), "black")
    font = ImageFont.load_default(size=96)
    text = "Wide"
    x, _, right, _ = font.getbbox(text)
    edge = 500 + (right - x) // 2 - 6
    draw = ImageDraw.Draw(image)
    draw.rectangle((edge, 0, 999, 999), fill="red")
    draw.rectangle((0, 0, 999 - edge, 999), fill="red")
    if vertical:
        image = image.transpose(Image.Transpose.TRANSPOSE)
    raw = BytesIO()
    image.save(raw, format="PNG")
    region = listing_service.TextRegion(box=(460, 460, 540, 540), source="宽", english=text,
                                        orientation="vertical" if vertical else "horizontal")
    result = Image.open(BytesIO(base64.b64decode(replace_text(raw.getvalue(), [region]))))
    if vertical:
        result = result.transpose(Image.Transpose.TRANSPOSE)
    ink = result.getchannel("G").point(lambda x: 255 if x > 150 else 0).getbbox()
    assert ink and (ink[0] < 1000 - edge or ink[2] > edge)
    assert 1000 - edge - 12 <= ink[0] and ink[2] <= edge + 12


@pytest.mark.parametrize("width", [800, 1600])
def test_clipped_vertical_label_uses_free_space_and_preserves_measurement(width):
    import base64
    from io import BytesIO
    from PIL import Image, ImageDraw
    from app.plugin.module_product.dianxiaomi.image_translation import replace_text

    image = Image.new("RGB", (1000, 1000), "black")
    draw = ImageDraw.Draw(image)
    draw.rectangle((503, 394, 535, 426), fill="white")
    draw.rectangle((503, 430, 535, 459), fill="white")
    draw.rectangle((503, 468, 535, 550), fill="white")
    raw = BytesIO()
    image.resize((width, width)).save(raw, format="PNG")
    region = listing_service.TextRegion(box=(500, 400, 540, 440), source="防水", english="Waterproof",
                                        orientation="vertical")
    result = Image.open(BytesIO(base64.b64decode(replace_text(raw.getvalue(), [region]))))
    assert result.size == (min(width, 1200),) * 2
    result = result.resize((1000, 1000)).convert("L")
    assert result.crop((500, 240, 540, 350)).getextrema()[1] > 180
    assert result.getpixel((520, 458)) < 40
    assert result.getpixel((520, 475)) > 210


@pytest.mark.asyncio
async def test_description_reuses_sku_link_and_falls_back_on_upload_failure():
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm
    from app.plugin.module_product.dianxiaomi_workflow import ListingImage

    form = ListingForm(MagicMock())
    body = AsyncMock()
    form.description = lambda: body
    body.evaluate.side_effect = ["<p><img></p>", None]
    urls = [f"https://example.org/{i}.jpg" for i in range(3)]
    images = [ListingImage(url=url, translated_jpeg="AAAA" * 30000 if i else None)
              for i, url in enumerate(urls)]
    saved = "https://example.org/upload.jpg"
    form.saved_images["variants"] = {"A": saved}
    form.upload_detail_image = AsyncMock(side_effect=ListingIncomplete(
        ListingIssue(field="详情图", message="第 3 张上传失败，使用原链接")
    ))
    await form.fill_description(SimpleNamespace(localized_images=True, images=images,
                                variants=[SimpleNamespace(image=urls[1], sku_code="A")]))
    assert form.saved_images["description"] == [urls[0], saved, urls[2]]
    form.upload_detail_image.assert_awaited_once_with(images[2], 3)
    assert len(form.issues) == 1 and "第 3 张" in form.issues[0].message


@pytest.mark.asyncio
async def test_notice_handler_only_clicks_close():
    from app.plugin.infra.crawler.product_jobs.dianxiaomi_page import watch_notices

    page = MagicMock()
    page.add_locator_handler = AsyncMock()
    await watch_notices(page)
    selector = page.locator.call_args.args[0]
    assert ".notice-list-modal__header-close:visible" in selector
    assert all("close" in part for part in selector.split(","))
    button, handler = page.add_locator_handler.await_args.args
    button.click = AsyncMock()
    await handler()
    button.click.assert_awaited_once()


@pytest.mark.asyncio
async def test_detail_reuses_new_link_even_for_small_translations():
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm
    from app.plugin.module_product.dianxiaomi_workflow import ListingImage

    form = ListingForm(MagicMock())
    body = AsyncMock()
    body.evaluate.side_effect = ["<p><img></p>", None]
    form.description = lambda: body
    link = "https://example.org/new.jpg"
    form.upload_detail_image = AsyncMock(return_value=link)
    image = ListingImage(url="https://example.org/original.jpg", translated_jpeg="YWJj")
    await form.fill_description(SimpleNamespace(localized_images=True, variants=[], images=[image, image]))
    form.upload_detail_image.assert_awaited_once_with(image, 1)
    assert body.evaluate.await_args_list[0].args[1] == [link, link]


@pytest.mark.asyncio
async def test_detail_keeps_only_persistent_links_from_existing_editor():
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm

    form = ListingForm(MagicMock())
    body = MagicMock()
    link = "https://example.org/old.jpg"
    body.locator.return_value.evaluate_all = AsyncMock(return_value=[
        "data:image/jpeg;base64,YWJj", link, "blob:https://example.org/a", "file:///tmp/test", None,
    ])
    body.evaluate = AsyncMock(side_effect=["<p><img></p>", None])
    body.press = AsyncMock()
    form.description = lambda: body
    await form.fill_description(SimpleNamespace(localized_images=False))
    assert form.saved_images["description"] == [link]
    assert form.issues[0].field == "详情图"


@pytest.mark.asyncio
@pytest.mark.parametrize("codes", [[0], [1, 0], [1, 1]])
async def test_detail_callback_and_preview_before_confirm(codes):
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm

    page = MagicMock()
    form = ListingForm(page)
    dialog = page.locator.return_value.filter.return_value
    dialog.count = AsyncMock(return_value=1)
    dialog.wait_for = AsyncMock()
    events = []
    dialog.evaluate = AsyncMock(side_effect=lambda *_: events.append("preview") or True)
    dialog.get_by_role.return_value.click = AsyncMock(side_effect=lambda **kw: events.append(
        "confirm" if kw["timeout"] == 10000 else "cancel"
    ))
    page.locator.return_value.filter.return_value.first.locator.return_value.click = AsyncMock()
    page.frame_locator.return_value.get_by_text.return_value.click = AsyncMock()
    dialog.get_by_text.return_value.click = AsyncMock()
    url = "https://example.org/detail.jpg"
    form.description = MagicMock()
    form.description.return_value.locator.return_value.evaluate_all = AsyncMock(
        side_effect=lambda *_: [url] if "confirm" in events else []
    )
    upload = AsyncMock()
    upload.set_files.side_effect = lambda *_: events.append("file")
    replies = iter(codes)

    async def resolved(value):
        return value

    def context(value):
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=SimpleNamespace(value=resolved(value)))
        return cm

    response = SimpleNamespace(status=200, ok=True, json=AsyncMock(
        side_effect=lambda: events.append("callback") or {"code": next(replies)}
    ))
    page.expect_file_chooser.side_effect = lambda **kw: context(upload)
    page.expect_response.side_effect = lambda *a, **kw: context(response)
    item = SimpleNamespace(translated_jpeg="YWJj")
    if codes[-1]:
        with pytest.raises(ListingIncomplete) as exc:
            await form.upload_detail_image(item, 4)
        assert "第2次" in exc.value.issues[0].message
        assert events == ["file", "callback", "cancel"] * 2
    else:
        assert await form.upload_detail_image(item, 4) == url
        assert events == ["file", "callback", "cancel"] * (len(codes)-1) + [
            "file", "callback", "preview", "confirm"
        ]


@pytest.mark.parametrize("orientation", ["horizontal", "vertical"])
def test_decorative_label_panel_covers_outline(orientation):
    import base64
    from io import BytesIO
    from PIL import Image, ImageDraw
    from app.plugin.module_product.dianxiaomi.image_translation import replace_text

    source = Image.new("RGB", (400, 400), "navy")
    ImageDraw.Draw(source).rectangle((94, 94, 305, 305), fill="red")
    raw = BytesIO()
    source.save(raw, format="PNG")
    region = listing_service.TextRegion(box=(250, 250, 750, 750), source="柔软舒适",
                                       english="Soft and cozy", orientation=orientation, backdrop="panel")
    result = Image.open(BytesIO(base64.b64decode(replace_text(raw.getvalue(), [region]))))
    red, green, _ = result.getpixel((97, 160))
    assert red - green < 150  # Neither panel nor cream lettering may leave the red outline.
    assert result.getpixel((10, 10))[2] > 110
    assert result.crop((100, 100, 300, 300)).convert("L").getextrema()[1] > 200


def test_plain_label_corrects_orientation_offset_and_clipped_side():
    import base64
    from io import BytesIO
    from PIL import Image, ImageDraw
    from app.plugin.module_product.dianxiaomi.image_translation import TextRegion, replace_text

    im = Image.new("RGB", (1000, 1000), "black")
    draw = ImageDraw.Draw(im)
    draw.rectangle((200, 200, 249, 220), fill="white")
    draw.rectangle((700, 400, 733, 459), fill="white")
    draw.rectangle((738, 330, 740, 550), fill="white")
    draw.rectangle((200, 910, 279, 938), fill="white")
    draw.rectangle((284, 910, 320, 938), fill="white")
    raw = BytesIO()
    im.save(raw, format="PNG")
    regions = [
        TextRegion(box=(200, 200, 250, 221), source="实心", english="Solid", orientation="vertical"),
        TextRegion(box=(700, 400, 730, 460), source="空心", english="Hollow", orientation="vertical"),
        TextRegion(box=(200, 945, 280, 975), source="内直径", english="Inner diameter"),
    ]
    out = Image.open(BytesIO(base64.b64decode(replace_text(raw.getvalue(), regions)))).convert("L")
    ink = out.point(lambda v: 255 if v > 128 else 0)
    x, y, r, b = ink.crop((100, 100, 350, 350)).getbbox()
    assert r - x > 2 * (b - y) and b - y >= 14
    assert not ink.crop((730, 400, 735, 460)).getbbox()
    assert ink.getpixel((739, 424)) and ink.getpixel((285, 920))
    assert not ink.crop((0, 945, 320, 999)).getbbox()
    assert ink.crop((0, 910, 190, 939)).getbbox()


@pytest.mark.parametrize("vertical", [True, False])
def test_offset_label_requires_unique_row_or_column(vertical):
    from PIL import Image
    from app.plugin.module_product.dianxiaomi.image_translation import _snap_label_row

    im = Image.new("RGB", (150, 150))
    box = (50, 60, 100, 80)
    first = (50, 35, 100, 55)
    second = (50, 85, 100, 105)
    if vertical:
        box, first, second = [(y, x, b, r) for x, y, r, b in (box, first, second)]
    im.paste("white", first)
    assert _snap_label_row(im, box, (0, 0, 0), [box], vertical) == first
    im.paste("white", second)
    with pytest.raises(ValueError, match="ambiguous text position"):
        _snap_label_row(im, box, (0, 0, 0), [box], vertical)


def test_cleanup_follows_faint_strokes_but_leaves_detached_measurement():
    from PIL import Image
    from app.plugin.module_product.dianxiaomi.image_translation import _erase_and_check

    im = Image.new("RGB", (100, 100))
    im.paste("white", (30, 20, 50, 60))
    im.paste((52, 52, 52), (49, 40, 55, 44))
    im.paste("white", (57, 0, 59, 90))
    _erase_and_check(im, (30, 20, 50, 60), (29, 18, 51, 62), (0, 0, 0), [])
    assert im.getbbox() == (57, 0, 59, 90)


def test_repeated_labels_share_font_size():
    from io import BytesIO
    import base64
    from PIL import Image
    from app.plugin.module_product.dianxiaomi.image_translation import replace_text, TextRegion

    im = Image.new("RGB", (1000, 1000))
    boxes = [(100, 100, 190, 132), (400, 400, 480, 426)]
    for box in boxes:
        im.paste("white", box)
    raw = BytesIO()
    im.save(raw, format="PNG")
    labels = [TextRegion(box=box, source="示例", english="Example", orientation="vertical") for box in boxes]
    data = replace_text(raw.getvalue(), labels)
    result = Image.open(BytesIO(base64.b64decode(data))).convert("L").point(lambda v: 255 if v > 128 else 0)
    bounds = [result.crop((0, y, 1000, y+100)).getbbox() for y in (80, 380)]
    assert all(r-x > b-y > 14 for x, y, r, b in bounds)
    assert abs((bounds[0][3]-bounds[0][1]) - (bounds[1][3]-bounds[1][1])) <= 1
