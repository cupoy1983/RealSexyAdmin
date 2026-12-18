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
    assert translated_text(region.model_copy(update={"source": "立体", "english": "3D"})) == "3D"
    assert translated_text(region.model_copy(update={"source": "长 18 厘米", "english": "Length 18.0 cm"})) == "Length 18.0 cm"
    with pytest.raises(ValueError, match="contains Chinese"):
        translated_text(region.model_copy(update={"english": "长 18 cm"}))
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
    form.category_selection = MagicMock(return_value=AsyncMock())
    form.category_selection.return_value.count.return_value = 0
    form.attribute_gaps = AsyncMock(return_value=([], []))
    form.field.side_effect = lambda name: AsyncMock(count=AsyncMock(return_value=1)) if name in ("海关监管属性", "欧盟责任人") else field
    form.clear_custom_attributes = AsyncMock()
    form.bulk_logistics = AsyncMock()
    form.fill_variants = AsyncMock(side_effect=ListingIncomplete(ListingIssue(field="供货价")))
    form.fill_description = AsyncMock()
    form.fill_primary = AsyncMock(return_value=None)
    form.fill_marketing = AsyncMock()
    form.fill_customs = AsyncMock(return_value={"税率代码": "fixture"})
    form.fill_compliance = AsyncMock(return_value={"欧盟责任人": "fixture"})
    customs, compliance = await form.fill(pending_listing())
    form.bulk_logistics.assert_awaited_once()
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
    monkeypatch.setattr(listing_service, "missing_images", AsyncMock(return_value={}))
    args = ("Example", ["Silver"], ["https://img.alicdn.com/sample.png"])
    if expected:
        with pytest.raises(listing_service.CustomException, match=expected):
            await listing_service.english_content(*args, redis=object())
    else:
        assert (await listing_service.english_content(*args, redis=object())).images[0].white_background
    assert primary.await_count == (2 if failure in network_failures else 1)
    used_backup = bool(failure and failure not in recovered_failures and not expected)
    uses_openai = primary_base == "https://api.openai.com/v1"
    assert transport.call_count == int(uses_openai) + int(used_backup)
    if uses_openai:
        assert transport.call_args_list[0].kwargs["proxy"] == (proxy_url or None)
        assert transport.call_args_list[0].kwargs["trust_env"] is False
        assert sdk.call_args_list[0].kwargs["http_client"] is transport.return_value
    else:
        assert "http_client" not in sdk.call_args_list[0].kwargs
    if used_backup:
        backup.assert_awaited_once()
        assert sdk.call_args_list[1].kwargs["http_client"] is transport.return_value
        assert transport.call_args.kwargs["trust_env"] is False
        assert transport.call_args.kwargs.get("proxy") is None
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
    assert "店小秘表单校验" in issues[-1].message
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
    monkeypatch.setattr(listing_service, "missing_images", AsyncMock(return_value={}))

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
            result = await listing_service.english_content(*args, image_only=True)
            assert not result.images and "商品图1" in result.failures
        partial = await listing_service.english_content(*args)
        assert "产品标题" in partial.failures and "英文描述" in partial.failures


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


@pytest.mark.parametrize("category", [
    "阴茎增大(Pumps & Enlargers)", "性玩具套装(Sex Toys Kits)", "Penis Pump(阴茎泵)", "肛塞(Anal Plug)", "",
])
async def test_listing_common_attributes(category):
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm

    form = ListingForm(MagicMock())
    form.field = MagicMock()
    form.field.return_value.count = AsyncMock(return_value=1)
    form.category_selection = MagicMock()
    form.category_selection.return_value.count = AsyncMock(return_value=int(bool(category)))
    form.field.return_value.wait_for = AsyncMock()
    form.category_selection.return_value.all_inner_texts = AsyncMock(return_value=[category])
    form.attempt = AsyncMock(return_value=None)
    listing = pending_listing()
    assert listing.power_supply is None
    await form.fill(listing)
    calls = {call.args[0]: call for call in form.attempt.await_args_list}
    assert calls["品牌(Brand Name)"].kwargs["allow_sync"] is True
    assert calls["带电及电源方式"].args[2] is None
    for field, value in (("高关注化学品", "无"), ("产地（国家或地区）", "中国大陆"), ("是否性暗示", "否")):
        assert calls[field].args[3] == value
    form.category_selection.return_value.count.assert_awaited_once()


@pytest.mark.asyncio
async def test_customs_retries_open_once(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    pw = pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm, ListingIncomplete

    page = MagicMock()
    form = ListingForm(page)
    form.customs_values = AsyncMock(return_value={})
    form.field = MagicMock()
    control = form.field.return_value.get_by_role.return_value
    control.count = AsyncMock(return_value=1)
    control.is_checked = AsyncMock(return_value=True)
    control.click = AsyncMock()
    control.inner_text = AsyncMock(return_value="添加海关监管")
    dialog = page.locator.return_value.filter.return_value
    dialog.count = AsyncMock(return_value=0)
    dialog.wait_for = AsyncMock(side_effect=pw.TimeoutError("timeout"))
    page.locator.return_value.count = AsyncMock(return_value=0)
    with pytest.raises(ListingIncomplete):
        await form.fill_customs(None)
    assert control.click.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("button", ["添加海关监管", "更新海关监管"])
async def test_existing_tax_code_skips_all_customs_controls(button):
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm

    form = ListingForm(MagicMock())
    form.field = MagicMock()
    field = form.field.return_value
    field.get_by_role.return_value.inner_text = AsyncMock(return_value=button)
    field.locator.return_value.evaluate_all = AsyncMock(return_value={})
    field.inner_text = AsyncMock(return_value=f"税率代码：1234567890 查询税率详情\n{button}")
    assert await form.fill_customs(None) == {"税率代码": ["1234567890"]}
    field.get_by_role.assert_not_called()


@pytest.mark.asyncio
async def test_customs_update_reads_inline_tax_code_without_waiting_for_dialog(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    page = MagicMock()
    form = dx.ListingForm(page)
    form.field = MagicMock()
    control = form.field.return_value.get_by_role.return_value
    control.count = AsyncMock(return_value=1)
    control.is_checked = AsyncMock(return_value=True)
    control.click = AsyncMock()
    control.inner_text = AsyncMock(return_value="更新海关监管")
    summary = {"税率代码": ["1234567890"]}
    form.customs_values = AsyncMock(side_effect=[{}, {}, summary])
    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    page.locator.reset_mock()

    assert await form.fill_customs(None) == summary
    control.click.assert_awaited_once()
    page.locator.assert_not_called()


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
    pages.pending_fields[FIRST, ALI] = (MagicMock(), "", {}, {}, saved)
    assert await pages.find_pending(FIRST, ALI) == "original"
    form.repair_missing_images.assert_awaited_once()
    assert form.verify_saved.await_count == 2 and pages.open_editor.await_count == 3
    pages.pending_fields[FIRST, ALI] = (MagicMock(), "", {}, {}, dict(saved, repair_allowed=True))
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
    text = "WWW"
    x, _, right, _ = font.getbbox(text)
    edge = 500 + (right - x + 1) // 2 - 3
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
    assert max(0, 1000 - edge - ink[0]) + max(0, ink[2] - edge) <= 10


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
    assert all("close" in part or part == ".guide-overlay:visible:has(.guide-btn)" for part in selector.split(","))
    _, handler = page.add_locator_handler.await_args.args
    close = page.locator.return_value.last
    close.count = AsyncMock(side_effect=[1, 0])
    close.click = AsyncMock()
    guide = page.locator.return_value
    guide.count = AsyncMock(return_value=0)
    guide.get_by_text.return_value.filter.return_value.last.count = AsyncMock(return_value=0)
    await handler()
    close.click.assert_awaited_once()


@pytest.mark.asyncio
async def test_guide_rechecks_after_timeout(monkeypatch):
    pw = pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs import dianxiaomi_page as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    page = MagicMock()
    page.is_closed.return_value = False
    guide = page.locator.return_value
    guide.last.count = AsyncMock(return_value=0)
    dismiss, skip = MagicMock(), MagicMock()
    guide.get_by_text.side_effect = [dismiss, skip]
    first = skip.filter.return_value.last
    second = dismiss.filter.return_value.last
    first.count = AsyncMock(side_effect=[1, 0, 0])
    first.click = AsyncMock()
    second.count = AsyncMock(side_effect=[0, 1, 1])
    second.dispatch_event = AsyncMock(side_effect=[pw.TimeoutError("not ready"), None])
    guide.count = AsyncMock(side_effect=[1, 1, 0])
    await dx.dismiss_overlays(page)
    first.click.assert_awaited_once()
    assert second.dispatch_event.await_count == 2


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


def _ai_response(doc):
    import json
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
        content=doc if isinstance(doc, str) else json.dumps(doc),
    ))])


@pytest.mark.parametrize("retry", ["success", "invalid", "timeout"])
async def test_repair_preserves_skus_and_first_valid_fields(monkeypatch, retry):
    monkeypatch.setattr(listing_service, "missing_images", AsyncMock(return_value={}))
    svc = listing_service
    monkeypatch.setattr(svc, "settings", SimpleNamespace(
        OPENAI_BASE_URL="https://example.org", OPENAI_MODEL="test", OPENAI_API_KEY="fixture",
    ))
    fixture = pending_listing().model_dump(mode="json")
    variants = [{**fixture["variants"][0], "sku_code": f"TEST-0{i}", "name": "规格"} for i in (1, 2, 3)]
    urls = ["https://img.alicdn.com/sample.png", "https://img.alicdn.com/other.png"]
    monkeypatch.setattr(svc, "listing_facts", AsyncMock(return_value=(
        "Product", variants, urls, None, fixture["shipping_origin"], {"merchant_code": "OA-TEST"},
    )))
    first = {"title": "Long title " * 18, "description": "Description", "variants": ["Small", "中", "Large"],
             "images": [{"number": 1, "usable": True, "white_background": True, "human_presence": "none",
                         "reason": "ok", "has_chinese": False},
                        {"number": 2, "usable": True, "reason": "ok", "has_chinese": True,
                         "text_regions": [{"box": [1, 1, 20, 1050], "source": "尺寸", "english": "Size"}]}]}
    repaired = {"title": "Changed", "variants": ["X", "Medium", "Y"],
                "images": [{"number": 2, "usable": True, "reason": "ok", "has_chinese": False}]}
    client = MagicMock()
    request = AsyncMock(side_effect=[_ai_response(first), {
        "success": _ai_response(repaired), "invalid": _ai_response("broken"), "timeout": TimeoutError(),
    }[retry]])
    client.__aenter__.return_value.chat.completions.create = request
    monkeypatch.setattr(svc, "AsyncOpenAI", lambda **kwargs: client)
    notify = AsyncMock()
    monkeypatch.setattr(svc, "notify_image_failures", notify)
    batch = (await svc.prepare_batch(None, None, {FIRST: (1, False)}))[FIRST]
    data = batch["listing"]
    parsed = listing_service.ListingPreparation.model_validate(batch)
    assert parsed.listing.variants[1].stock == 5
    assert request.await_count == 2
    messages = request.await_args.kwargs["messages"]
    assert messages[-2]["role"] == "assistant" and messages[-2]["content"] == _ai_response(first).choices[0].message.content
    assert '"source"' in messages[-1]["content"]
    assert data["title"].startswith("Long") and len(data["title"]) <= 124
    assert data["description"] == "Description" and data["images"][0]["white_background"]
    assert len(data["images"]) == 2
    assert [v.get("name") for v in data["variants"]] == ["Small", "Medium" if retry == "success" else None, "Large"]
    assert all(v["stock"] == 5 and v["package"]["weight_kg"] == .02 for v in data["variants"])
    if retry == "success":
        assert not batch["issues"]
    else:
        assert any(i.get("sku") == "TEST-02" for i in batch["issues"])
        assert "OA 校验" in str(notify.await_args) and "跳过名称" in str(notify.await_args)
        assert "坐标" in str(notify.await_args) and "图2" in str(notify.await_args)


def test_duplicate_image_indices_and_variant_count_do_not_shift_data():
    valid = {"number": 1, "usable": True, "reason": "ok"}
    doc = {"title": "Title", "description": "中文", "variants": ["Large"],
           "images": [valid, valid, dict(valid, number=3)]}
    out = listing_service._parse_content(_ai_response(doc), ["a", "b"], 3, False)
    assert out.title == "Title" and out.description is None
    assert out.variants == [None, None] and [i.number for i in out.images] == [3]
    assert "重复" in out.failures["商品图1"] and "缺少" in out.failures["商品图2"]


async def test_failed_listing_still_supplies_package_rows(monkeypatch):
    fixture = pending_listing().model_dump(mode="json")
    monkeypatch.setattr(listing_service, "listing_facts", AsyncMock(return_value=(
        "Example", fixture["variants"], [fixture["images"][0]["url"]], None, fixture["shipping_origin"], {},
    )))
    monkeypatch.setattr(listing_service, "english_content", AsyncMock(
        side_effect=listing_service.CustomException(msg="测试超时")))
    monkeypatch.setattr(listing_service, "notify_image_failures", AsyncMock())
    data = (await listing_service.prepare_batch(None, None, {FIRST: (1, False)}))[FIRST]
    assert data["listing"]["variants"][0]["package"]["weight_kg"] == .02
    assert data["issues"][0]["message"] == "OA 调用刊登模型失败：测试超时"


def test_ai_failure_reasons_are_specific_and_do_not_echo_payload():
    parse = listing_service._parse_content
    invalid = parse(_ai_response('{"private":"hidden",'), [], 0, False)
    assert "解析失败" in invalid.failures["响应"] and "hidden" not in str(invalid.failures)
    assert "空内容" in parse(_ai_response(""), [], 0, False).failures["响应"]
    review = {"number": 1, "usable": True, "reason": "ok", "text_regions": [
        {"source": "说明", "english": "Info", "orientation": "bad", "box": [1, 2, 3, 4]},
    ]}
    result = parse(_ai_response({"images": [review]}), [], 1, True)
    assert "文字框第1项排列方向不在允许范围" in result.failures["商品图1"]
    assert "bad" not in result.failures["商品图1"]


@pytest.mark.parametrize("vertical", [False, True])
@pytest.mark.parametrize("offset", [0, 23, 38])
def test_align_caption_near_measurement_preserves_numbers(vertical, offset):
    from PIL import Image
    from app.plugin.module_product.dianxiaomi.image_translation import _align_caption, _erase_and_check, _cover_strokes

    image = Image.new("RGB", (300, 300), "white")
    for x in (60, 94, 128):
        image.paste("black", (x, 120, x+31, 152))
    image.paste("black", (162, 120, 178, 152))
    image.paste("black", (55, 50, 57, 180))
    box = (58, 120+offset, 180, 142+offset)
    if vertical:
        image = image.transpose(Image.Transpose.TRANSPOSE)
        box = box[1], box[0], box[3], box[2]
    bg = (255, 255, 255)
    found = _align_caption(image, box, bg, 3, vertical, [])
    assert found == ((120, 60, 152, 159) if vertical else (60, 120, 159, 152))
    _erase_and_check(image, found, _cover_strokes(image, found, bg, []), bg, [])
    if vertical:
        image = image.transpose(Image.Transpose.TRANSPOSE)
    assert image.crop((60, 120, 159, 152)).convert("L").getextrema() == (255, 255)
    assert image.getpixel((162, 125)) == image.getpixel((56, 125)) == (0, 0, 0)


def test_expansion_prefers_clear_side_then_model_hint():
    from app.plugin.module_product.dianxiaomi.image_translation import _expansion_shift

    assert _expansion_shift(30, 45, 12, 50, 50, False, "right") == 30
    assert _expansion_shift(30, 10, 45, 50, 50, True, "up") == 0
    assert _expansion_shift(30, 45, 45, 50, 50, True, "up") == 30
    assert _expansion_shift(30, 45, 45, 50, 50, False, "right") == 0


def test_bad_box_does_not_discard_other_translations():
    from io import BytesIO
    from PIL import Image
    from app.plugin.module_product.dianxiaomi.image_translation import replace_text

    label = dict(box=[500, 400, 650, 500], source="宽", english="Wide", expand_toward="right")
    photo = dict(number=1, usable=True, reason="ok", has_chinese=True,
                 text_regions=[dict(label, box=[]), dict(label, box=[100, 100, 200, 200], source="长1"), label])
    doc = dict(title="Title", description="Description", variants=[], images=[photo])
    out = listing_service._parse_content(_ai_response(doc), [], 1, False)
    assert "商品图1" in out.failures
    regions = out.images[0].text_regions
    assert len(regions) == 2
    raw = BytesIO()
    Image.new("RGB", (500, 500), "black").save(raw, format="PNG")
    errors = []
    assert replace_text(raw.getvalue(), regions, failures=errors) == replace_text(raw.getvalue(), regions[1:])
    assert [(i, str(e)) for i, e in errors] == [(1, "mixed text region")]


@pytest.mark.asyncio
@pytest.mark.parametrize("stall", ["write", "read"])
async def test_slow_shop_keeps_next_shop_and_never_repeats_save(monkeypatch, stall):
    from app.plugin.infra.crawler.product_jobs import dianxiaomi_page as dx

    second = dx.ClaimShop(ALI.platform, "second")
    page = AsyncMock()
    page.pending_fields = {}
    page.find_claim.return_value = "claimed"
    traced = dx.TracedPages(page, "test")
    assert traced._budget("填写并保存", None) == 360
    original = traced._budget

    def budget(label, key):
        if key[1] == ALI and label == ("填写并保存" if stall == "write" else "保存后回查"):
            return .01
        return original(label, key)

    monkeypatch.setattr(traced, "_budget", budget)

    async def find(url, shop):
        if (url, shop) not in traced.saved:
            return None
        if shop == ALI and stall == "read":
            await dx.asyncio.Event().wait()
        return "verified"

    async def save(url, shop, listing):
        if shop == ALI and stall == "write":
            await dx.asyncio.Event().wait()

    page.find_pending.side_effect = find
    page.save_pending.side_effect = save
    rows = await process_pending_batch(traced, {FIRST: ListingPreparation(listing=pending_listing())}, [ALI, second])
    assert [row.state for row in rows] == ["check_required", "pending"]
    assert "超时" in str(traced.output(rows[0])["issues"])
    assert page.save_pending.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [False, True])
async def test_filter_bounds_response_headers_and_body(monkeypatch, body):
    from unittest.mock import MagicMock
    from app.plugin.infra.crawler.product_jobs import dianxiaomi_page as dx

    monkeypatch.setattr(dx, "FILTER_SECONDS", .02)
    page = MagicMock()
    event = page.expect_request.return_value.__aenter__.return_value
    event.value = dx.asyncio.get_running_loop().create_future()
    request = AsyncMock()
    event.value.set_result(request)
    response = MagicMock(ok=True)
    request.response.return_value = response
    if body:
        response.body = dx.asyncio.Event().wait
    else:
        request.response = dx.asyncio.Event().wait
    with pytest.raises(PageResultUnknown, match="正文超时" if body else "响应头超时"):
        await dx.DianxiaomiPages(page, {})._after_query("/filter", AsyncMock())


@pytest.mark.asyncio
async def test_sku_same_bytes_skip_upload_even_with_unchanged_url(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    link = "https://cdn.dianxiaomi.com/sku.jpg"
    image = SimpleNamespace(translated_jpeg="YWJj")
    client = dx.httpx.AsyncClient
    transport = dx.httpx.MockTransport(lambda req: dx.httpx.Response(200, content=b"abc"))
    monkeypatch.setattr(dx.httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    form = dx.ListingForm(MagicMock())
    form.image_previews = AsyncMock(return_value=[link])
    form.upload_image = AsyncMock()
    assert await form.upload_sku_image(None, image, ListingIssue(field="规格图", sku="A")) == link
    form.upload_image.assert_not_awaited()
    assert await form.matching_sku_preview([link], SimpleNamespace(translated_jpeg="YWJjZA==")) is None
    assert await form.matching_sku_preview([link, link], image) is None
    assert await form.matching_sku_preview(["https://other.example/sku.jpg"], image) is None


def test_sku_readback_resolves_only_confirmed_upload_warnings():
    from app.plugin.infra.crawler.product_jobs import dianxiaomi_page as dx
    from app.plugin.module_product.dianxiaomi_workflow import ClaimResult

    traced = dx.TracedPages(SimpleNamespace(confirmed_skus={(FIRST, ALI): {"A"}}), "test")
    issues = ({"field": "规格图", "sku": "A"}, {"field": "规格图", "sku": "B"}, {"field": "库存", "sku": "A"})
    assert traced.output(ClaimResult(FIRST, ALI, "pending", issues=issues))["issues"] == issues[1:]
    assert traced.output(ClaimResult(FIRST, ALI, "check_required", issues=issues))["issues"] == issues


def deletion_job(queue, key, state="succeeded"):
    shops = [{"name": name, "platform": "aliexpress_full", "draft_name": name} for name in ("A", "B")]
    job, _ = queue.submit("owner", key, {"shops": shops, "source_urls": [FIRST]})
    queue.claim()
    items = [{"shop": {"platform": s["platform"], "shop_id": s["name"]}, "source_url": FIRST,
              "state": "pending", "record_id": s["name"]} for s in shops]
    queue.finish(job["job_id"], state, result={"items": items})
    return job["job_id"]


def test_delete_store_lookup():
    from app.plugin.infra.crawler.product_jobs.dianxiaomi_delete import check

    def client(path, form):
        if not form:
            return {"code": 0, "data": {"shopMap": {"1": {"platform": "aliChoice", "name": "A", "id": 1}}}}
        assert form["shopId"] == 1
        rows = []
        if form["dxmState"] == "online":
            rows = [{"idStr": "9", "sourceUrl": FIRST + "?x=1", "shopId": 1, "dxmState": "online",
                     "productStatus": "OFFLINE", "variationList": []}]
        return {"code": 0, "data": {"productParam": form, "emailVerify": False,
                "page": {"totalSize": len(rows), "totalPage": 1, "pageNo": 1, "pageSize": 50, "list": rows}}}

    key = FIRST, "aliexpress_full", "A"
    assert check(client, {key: (set(), set())}) == {key: "已下架"}
    assert check(client, {key: (set(), set())}, collection=True) == {key: ("在线产品", "9")}
    with pytest.raises(ValueError, match="核实失败"):
        check(lambda *_: {}, {key: (set(), set())})


def test_list_verification_retries_only_transient_errors():
    from app.plugin.infra.crawler.product_jobs.dianxiaomi_delete import ListRequestError, request_json

    page = MagicMock()
    page.evaluate.side_effect = [{"status": 503}, {"status": 200, "body": {"code": 0}}]
    report = MagicMock()
    assert request_json(page, "choiceProduct/pageList.json", {}, report) == {"code": 0}
    assert [entry.args[3] for entry in report.call_args_list] == ["HTTP 503", "HTTP 200"]

    page.evaluate.reset_mock(side_effect=True, return_value=True)
    page.evaluate.return_value = {"status": 403}
    with pytest.raises(ListRequestError, match="第 1 次请求返回 HTTP 403"):
        request_json(page, "choiceProduct/pageList.json", {})
    page.evaluate.assert_called_once()


def test_list_diagnostic_writes_screenshot(tmp_path, monkeypatch):
    from app.plugin.infra.crawler.product_jobs.dianxiaomi_delete import capture_diagnostic

    page = MagicMock()
    page.screenshot.return_value = b"diagnostic"
    monkeypatch.delenv("COLLECTOR_DIANXIAOMI_ERROR_SCREENSHOTS_DIR", raising=False)
    capture_diagnostic(page, tmp_path, "发布中核实失败", ["HTTP 503"])
    page.screenshot.assert_not_called()
    monkeypatch.setenv("COLLECTOR_DIANXIAOMI_ERROR_SCREENSHOTS_DIR", str(tmp_path))
    capture_diagnostic(page, tmp_path, "发布中核实失败", ["HTTP 503"])
    images = list(tmp_path.glob("*-接口诊断.jpg"))
    assert len(images) == 1 and images[0].read_bytes() == b"diagnostic"
    assert "HTTP 503" in page.locator.return_value.evaluate.call_args.args[1]


def test_delete_verified_scope_restart(tmp_path):
    path = tmp_path / "queue.db"
    queue = ClaimQueue(path)
    queue.set_enabled(True)
    previous = deletion_job(queue, "previous-key")
    identifier = deletion_job(queue, "current-key")
    a, b = [(FIRST, "aliexpress_full", name) for name in "AB"]
    with pytest.raises(ValueError, match="待发布"):
        queue.delete_verified("owner", identifier, None, lambda targets: {b: "待发布"})
    with pytest.raises(ValueError):
        queue.delete_verified("other", identifier, a, lambda targets: {})
    assert len(queue.get("owner", identifier, result=True)["items"]) == 2

    def absent(targets):
        assert set(targets) == {a}
        return {}

    queue.delete_verified("owner", identifier, a, absent)
    queue = ClaimQueue(path)
    assert len(queue.get("owner", identifier, result=True)["items"]) == 1
    batch = ClaimBatch(
        source_urls=[FIRST],
        shops=[dict(platform="aliexpress_full", name=name, draft_name=name) for name in "AB"],
    )
    historical = queue.preflight("owner", batch)["matches"]
    assert [(result["name"], result["batch_id"]) for result in historical] == [("A", previous), ("B", identifier)]
    with queue.connection() as db:
        assert [r[0] for r in db.execute("SELECT shop FROM pending_records")] == ["B"]
    queue.delete_verified("owner", identifier, None, lambda targets: {})
    assert len(queue.overview("owner")["jobs"]) == 1
    with ClaimQueue(path).connection() as db:
        assert not db.execute("SELECT * FROM pending_records").fetchall()


def test_delete_failed_requires_check(tmp_path):
    queue = ClaimQueue(tmp_path / "queue.db")
    queue.set_enabled(True)
    identifier = deletion_job(queue, "failed-key", "failed")
    with pytest.raises(ValueError):
        queue.delete_verified("owner", identifier, None, lambda targets: None)
    assert queue.get("owner", identifier)["can_delete"]
    queue.delete_verified("owner", identifier, None, lambda targets: {})
    assert not queue.overview("owner")["jobs"]


def test_delete_needs_login_after_verifying_no_remote_record(tmp_path):
    queue = ClaimQueue(tmp_path / "queue.db")
    queue.set_enabled(True)
    key = FIRST, "aliexpress_full", "A"
    request = {"source_urls": [FIRST], "shops": [
        {"platform": key[1], "name": key[2], "draft_name": "A"},
    ]}
    job, _ = queue.submit("owner", "needs-login-delete", request)
    identifier = job["job_id"]
    queue.claim()
    queue.finish(identifier, "needs_login")

    assert queue.get("owner", identifier)["can_delete"]
    with pytest.raises(ValueError, match="采集箱"):
        queue.delete_verified("owner", identifier, None, lambda _: {key: "采集箱"})
    assert queue.get("owner", identifier)["state"] == "needs_login"

    verify = MagicMock(return_value={})
    queue.delete_verified("owner", identifier, None, verify)
    verify.assert_called_once_with({key: (set(), set())})
    assert not queue.preflight("owner", ClaimBatch.model_validate(request))["matches"]


@pytest.mark.parametrize("state", ["queued", "running", "needs_verification"])
def test_reject_delete_non_failed_batch(tmp_path, state):
    from app.plugin.infra.crawler.product_jobs.schema import JobError

    queue = ClaimQueue(tmp_path / "queue.db")
    queue.set_enabled(True)
    job, _ = queue.submit("owner", "test-retain", {"shops": [], "source_urls": [FIRST]})
    identifier = job["job_id"]
    if state != "queued":
        queue.claim()
        if state != "running":
            queue.finish(identifier, state, result={"items": []})
    assert not queue.get("owner", identifier)["can_delete"]
    with pytest.raises(ValueError):
        queue.delete_verified("owner", identifier, None, lambda targets: {})
    assert queue.get("owner", identifier)["state"] == state


@pytest.mark.parametrize("field", ["source_text", "original", "original_text", "chinese", "zh", "text"])
def test_region_accepts_only_unambiguous_chinese_source(field):
    region = {"box": [10, 20, 60, 50], "english": "Width", field: "宽度"}
    raw = {"number": 4, "usable": True, "has_chinese": True, "reason": "ok", "text_regions": [region]}
    review, error = listing_service._review(raw, 4)
    assert not error and review.text_regions[0].source == "宽度"
    region[field] = "Width"
    assert listing_service._review(raw, 4)[0].text_regions[0].source == ""
    region.update(text="宽度", original="高度")
    assert listing_service._review(raw, 4)[0].text_regions[0].source == ""


@pytest.mark.asyncio
async def test_pending_preflight_retries_timeout_once_only(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    page = dx.AliexpressPendingPages(MagicMock(), {})
    failure = PageResultUnknown("筛选超时")
    failure.__cause__ = TimeoutError()
    page._read_pending = AsyncMock(side_effect=[failure, "existing"])
    assert await page.find_pending(FIRST, ALI) == "existing"
    page._read_pending = AsyncMock(side_effect=[failure, failure, "unexpected"])
    with pytest.raises(PageResultUnknown):
        await page.find_pending(FIRST, ALI)
    assert page._read_pending.await_count == 2
    page._read_pending = AsyncMock(return_value=None)
    assert await page.find_pending(FIRST, ALI) is None
    page._read_pending.assert_awaited_once()


@pytest.mark.parametrize("size,hint,vertical", [
    ((800, 400), "vertical", False), ((400, 800), "horizontal", True),
    ((600, 400), "vertical", False), ((400, 600), "horizontal", True),
    ((500, 500), "vertical", True), ((500, 500), None, False),
])
@pytest.mark.parametrize("source", [{}, {"source": None}, {"source": "  "}, {"source": "宽度"}])
def test_region_direction_uses_real_pixels_and_source_optional(size, hint, vertical, source):
    import base64
    from io import BytesIO
    from PIL import Image
    from app.plugin.module_product.dianxiaomi.image_translation import replace_text

    raw = {"box": [400, 400, 600, 600], "orientation": hint, "english": "Width", **source}
    doc = {"images": [{"number": 1, "usable": True, "has_chinese": True, "reason": "ok", "text_regions": [raw]}]}
    parsed = listing_service._parse_content(_ai_response(doc), [], 1, True)
    assert not parsed.failures
    buf = BytesIO()
    Image.new("RGB", size, "black").save(buf, format="PNG")
    result = Image.open(BytesIO(base64.b64decode(replace_text(buf.getvalue(), parsed.images[0].text_regions))))
    left, top, right, bottom = result.convert("L").point(lambda x: 255 if x > 128 else 0).getbbox()
    assert (bottom - top > right - left) == vertical


def test_no_source_still_requires_box_and_english():
    for region in ({"english": "Width"}, {"box": [10, 10, 50, 30]}, {"box": [1, 1, 1, 5], "english": "Width"}):
        review, error = listing_service._review({"number": 1, "reason": "ok", "usable": True,
                                                 "text_regions": [region]}, 1)
        assert review is None and error


def test_pending_preflight_and_missing_price(tmp_path):
    from app.plugin.module_product.dianxiaomi.batch_service import _plan

    queue = ClaimQueue(tmp_path / "claim.db")
    shops = [dict(platform="aliexpress_full", name=x, draft_name=x) for x in ("A", "B")]
    urls = [FIRST, SECOND, FIRST.replace("1.html", "3.html")]
    batch = ClaimBatch(source_urls=urls, shops=shops, listings={
        url: dict(listing=dict(variants=[dict(sku_code="TEST", package={}, supply_price_cny=price)], images=[]))
        for url, price in zip(urls, [None, 2, 3])
    })
    payload = batch.model_dump(exclude_none=True)
    assert ClaimBatch.model_validate(payload).listings[FIRST].listing.variants[0].supply_price_cny is None
    job, _ = queue.submit("office", "test-queue", payload)
    assert not _plan(payload, queue.preflight("office", batch)["matches"], False)[0]
    queue.set_enabled(True)
    queue.claim()
    assert all(row["busy"] for row in queue.preflight("office", batch)["matches"])
    queue.finish(job["job_id"], "succeeded", result={"items": [
        dict(state=state, source_url=url, shop=dict(platform="aliexpress_full", shop_id="A"), record_id="draft")
        for url, state in zip(urls, ("pending_existing", "check_required", "failed"))
    ]})
    matches = queue.preflight("office", batch)["matches"]
    assert not _plan(payload, matches, False)[0]
    assert not queue.preflight("other", batch)["matches"]
    with queue.connection() as db:
        db.execute("DELETE FROM jobs")
    retained = ClaimQueue(queue.path).preflight("office", batch)["matches"]
    assert [(item["url"], item["name"], item["record"]) for item in retained] == [(FIRST, "A", "draft")]


@pytest.mark.asyncio
async def test_batch_collect_once_then_edit_by_shop(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import dianxiaomi_batch as batch
    from app.plugin.infra.crawler.product_jobs.dianxiaomi_page import TracedPages

    urls = [f"https://detail.1688.com/offer/{n}.html" for n in range(1, 10)]
    shops = [ClaimShop("aliexpress_full", f"shop-{n}") for n in range(3)]
    items = {url: ListingPreparation(listing=pending_listing()) for url in urls}
    events = []
    adapter = AsyncMock()
    adapter.find_capture.return_value = None
    adapter.find_claim.return_value = "record"
    adapter.find_pending.return_value = "record"
    adapter.capture_many.side_effect = lambda links, targets: events.append("capture")
    adapter.save_existing_claim.side_effect = lambda url, shop, *_: events.append((shop, url))
    monkeypatch.setattr(batch.asyncio, "sleep", AsyncMock(side_effect=events.append))
    result = await batch.process_grouped(TracedPages(adapter, "test"), items, shops)
    assert adapter.method_calls[0] == call.capture_many(urls, tuple(shops))
    adapter.find_capture.assert_not_awaited()
    adapter.capture_many.assert_awaited_once_with(urls, tuple(shops))
    expected = ["capture"]
    for i, shop in enumerate(shops):
        if i:
            expected.append(30)
        for n, url in enumerate(urls):
            if n:
                expected.append(15)
            expected.append((shop, url))
    assert events == expected
    assert len(result) == 27 and all(row.state == "pending" for row in result)



@pytest.mark.asyncio
async def test_batch_checks_after_uncertain_submit_without_repeating_capture(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import dianxiaomi_batch as batch
    from app.plugin.infra.crawler.product_jobs.dianxiaomi_page import TracedPages

    adapter = AsyncMock()
    adapter.find_capture.return_value = None
    adapter.capture_many.side_effect = PageResultUnknown("提交响应超时")
    adapter.find_claim.return_value = "draft"
    adapter.find_pending.return_value = "draft"
    adapter.save_existing_claim.return_value = ()
    monkeypatch.setattr(batch.asyncio, "sleep", AsyncMock())
    items = {url: ListingPreparation(listing=pending_listing()) for url in (FIRST, SECOND)}
    result = await batch.process_grouped(TracedPages(adapter, "test"), items, [ALI])
    adapter.capture_many.assert_awaited_once_with([FIRST, SECOND], (ALI,))
    assert [item.state for item in result] == ["pending", "pending"]


def test_local_history_blocks_duplicate_until_verified_deletion(tmp_path):
    from app.plugin.infra.crawler.product_jobs.schema import JobError
    from app.plugin.module_product.dianxiaomi.batch_service import _plan

    queue = ClaimQueue(tmp_path / "queue.db")
    a = dict(platform="aliexpress_full", name="A", draft_name="A")
    b = dict(platform="aliexpress_full", name="B", draft_name="B")
    original = {"source_urls": [FIRST], "shops": [a]}
    mixed = {"source_urls": [FIRST, SECOND], "shops": [a, b]}
    submit = lambda key, request: queue.submit("owner", key, request, check_new=queue.check_new_submission)
    reservation = {**original, "preparing": True}
    first, _ = submit("first", reservation)
    queue.update_preparation("owner", "first", first["job_id"], original, "fail")
    assert submit("first", reservation)[1] is True
    with pytest.raises(JobError, match="claim_already_exists"):
        submit("second", original)
    matches = queue.preflight("owner", ClaimBatch.model_validate(mixed))["matches"]
    assert _plan(mixed, matches, False)[0] == {(1,): [FIRST], (0, 1): [SECOND]}
    key = FIRST, "aliexpress_full", "A"
    with pytest.raises(ValueError, match="采集箱"):
        queue.delete_verified("owner", first["job_id"], None, lambda targets: {key: "采集箱"})
    assert queue.preflight("owner", ClaimBatch.model_validate(original))["matches"]
    queue.delete_verified("owner", first["job_id"], None, lambda targets: {})
    assert submit("after-delete", original)[1] is False


@pytest.mark.asyncio
async def test_failed_development_step_saves_before_and_error_screenshots(tmp_path, monkeypatch):
    from app.plugin.infra.crawler.product_jobs.dianxiaomi_page import TracedPages

    monkeypatch.setenv("COLLECTOR_DIANXIAOMI_ERROR_SCREENSHOTS_DIR", str(tmp_path))
    page = MagicMock()
    page.screenshot = AsyncMock(side_effect=[b"before failure", b"at failure", b"before success"])
    pages = TracedPages(SimpleNamespace(page=page), "test-job")
    with pytest.raises(PageOperationFailed):
        await pages._step("确认店铺", FIRST, ALI, AsyncMock(side_effect=PageOperationFailed("rejected")))
    await pages._step("确认店铺", FIRST, ALI, AsyncMock(return_value=True))
    pictures = sorted((tmp_path / "test-job").glob("*.jpg"))
    assert [p.read_bytes() for p in pictures] == [b"before failure", b"at failure"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("already_enabled", "dialog_visible"), [(True, False), (False, False), (False, True)])
async def test_capture_uses_only_auto_claim_submit(already_enabled, dialog_visible):
    from app.plugin.infra.crawler.product_jobs.dianxiaomi_page import CAPTURE_PATH, ORIGIN, DianxiaomiPages

    page = MagicMock()
    page.url = ORIGIN + CAPTURE_PATH
    auto, consent, button, box, settings = [AsyncMock() for _ in range(5)]
    auto.is_checked.side_effect = [already_enabled, True]
    consent.is_checked.return_value = True
    box.input_value.return_value = FIRST + "\n" + SECOND
    page.get_by_placeholder.return_value = box
    page.locator.return_value.filter.return_value.locator.return_value.get_by_text.return_value = settings
    progress = MagicMock()
    progress.is_visible = AsyncMock(return_value=dialog_visible)
    progress.get_by_text.return_value = AsyncMock()
    progress.get_by_role.return_value = AsyncMock()

    def control(role, **kwargs):
        if role == "checkbox":
            return auto if kwargs["name"] == "自动认领" else consent
        if role == "dialog":
            return progress
        assert kwargs == {"name": "采集并自动认领", "exact": True}
        return button

    page.get_by_role.side_effect = control
    adapter = DianxiaomiPages(page, {})
    adapter._capture_page = AsyncMock()
    dialog = MagicMock()
    dialog.get_by_role.return_value = AsyncMock()
    dialog.wait_for = AsyncMock()
    adapter._select_targets = AsyncMock(return_value=dialog)
    await adapter.capture_many([FIRST, SECOND], (ALI,))
    box.fill.assert_awaited_once_with(FIRST + "\n" + SECOND)
    assert settings.click.await_count == int(not dialog_visible)
    assert auto.check.await_count == int(not already_enabled)
    adapter._select_targets.assert_awaited_once_with((ALI,))
    button.click.assert_awaited_once()


def test_preparation_is_not_executable_until_ready(tmp_path):
    queue = ClaimQueue(tmp_path / "claim.db")
    queue.set_enabled(True)
    batch = ClaimBatch(source_urls=[FIRST], shops=[
        {"platform": "aliexpress_full", "name": "测试目标", "draft_name": "测试目标"}
    ])
    body = batch.model_dump(exclude_none=True)
    request = dict(body, preparing=True)
    job, _ = queue.submit("office", "test-reserve", request)
    assert job["state"] == "preparing" and queue.claim() is None
    assert queue.preflight("office", batch)["matches"][0]["busy"]
    assert queue.submit("office", "test-reserve", request)[1]
    queue.update_preparation("office", "test-reserve", job["job_id"], body, "heartbeat")
    ready = dict(body, listings={FIRST: {"issues": [{"field": "商品来源"}]}})
    queue.update_preparation("office", "test-reserve", job["job_id"], ready, "ready")
    assert queue.claim()["job_id"] == job["job_id"]
    assert queue.claim() is None
    queue.report(job["job_id"], "保存后回查中")
    assert queue.overview("office")["jobs"][0]["progress"] == "保存后回查中"
    stale, _ = queue.submit("office", "test-stale", request)
    now = queue.clock()
    queue.clock = lambda: now + 181
    assert queue.claim() is None
    assert queue.get("office", stale["job_id"])["state"] == "failed"


@pytest.mark.parametrize("presence,expected", [("none", True), ("hands_only", True), ("other", False), ("unknown", False)])
def test_solid_black_primary_rule(presence, expected):
    review = listing_service.ImageReview(number=1, usable=True, reason="", black_background=True,
                                         human_presence=presence)
    assert review.eligible_primary is expected
    assert not review.model_copy(update={"white_background": True}).eligible_primary
    assert not review.model_copy(update={"usable": False}).eligible_primary


@pytest.mark.asyncio
@pytest.mark.parametrize("has_white", [True, False])
async def test_black_primary_never_goes_into_white_marketing_slot(has_white):
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm
    from app.plugin.module_product.dianxiaomi_workflow import ListingImage

    form = ListingForm(MagicMock())
    black = ListingImage(url="https://img.alicdn.com/black.jpg", black_background=True)
    white = ListingImage(url="https://img.alicdn.com/white.jpg", white_background=True)
    field = MagicMock()
    form.field = MagicMock(return_value=field)
    inputs = field.locator.return_value
    inputs.evaluate_all = AsyncMock(return_value=[black.url, white.url])
    inputs.all = AsyncMock(return_value=[AsyncMock(), AsyncMock()])
    labels = field.get_by_text.return_value.filter.return_value
    labels.count = AsyncMock(return_value=2)
    labels.nth.return_value.click = AsyncMock()
    result = await form.fill_primary([black, white] if has_white else [black])
    assert result == ((white.url, white.url) if has_white else (black.url, None))


@pytest.mark.asyncio
@pytest.mark.parametrize(("missing", "regenerate"), [
    ("白底图", False), ("场景图", False), ("both", False), ("", False), ("", True),
])
async def test_generate_for_either_marketing_slot(missing, regenerate, monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    form = dx.ListingForm(MagicMock())
    form.field = MagicMock()
    field = form.field.return_value
    field.count = AsyncMock(return_value=1)
    field.scroll_into_view_if_needed = AsyncMock()
    button = field.get_by_text.return_value.filter.return_value
    button.count = AsyncMock(return_value=1)
    button.click = AsyncMock()
    form.marketing_image = AsyncMock(side_effect=lambda name: bool(button.click.await_count) or missing not in (name, "both"))
    form.scene_key = AsyncMock(side_effect=["old.jpg", "new.jpg"])
    form.marketing_slot = MagicMock()
    delete = form.marketing_slot.return_value.locator.return_value
    delete.count = AsyncMock(return_value=1)
    delete.click = AsyncMock()
    monkeypatch.setattr(dx, "expect", lambda _: SimpleNamespace(to_be_visible=AsyncMock()))
    if regenerate:
        form.saved_images["translated_primary"] = "https://img.dianxiaomi.com/english.jpg"
    await form.fill_marketing()
    assert delete.click.await_count == int(regenerate)
    if regenerate:
        form.marketing_slot.assert_called_once_with("场景图")
        assert form.saved_images["scene_key"] == "new.jpg"
    assert button.click.await_count == int(bool(missing) or regenerate)


def test_recommended_category_display():
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import category_pattern

    pattern = category_pattern("Sex Toys Kits(性玩具套装)")
    assert pattern.fullmatch("性玩具套装（Sex Toys Kits）")
    assert pattern.fullmatch("Sex Toys Kits")
    assert not pattern.fullmatch("Anklets(脚链)")


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [True, False])
async def test_shop_control_retry_never_repeats_confirmation(monkeypatch, retry):
    pw = pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs import dianxiaomi_page as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    page = MagicMock()
    page.is_closed.return_value = False
    page.locator.return_value.count = AsyncMock(return_value=0)
    adapter = dx.DianxiaomiPages(page, {})
    action = AsyncMock(side_effect=[pw.TimeoutError("intercepts pointer events"), True])
    if retry:
        assert await adapter._shop_step("切换平台", action)
        assert action.await_count == 2
    else:
        with pytest.raises(dx.PageOperationFailed, match="点击确定.*点击被遮挡.*未提交"):
            await adapter._shop_step("点击确定", action, retry=False)
        action.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("gap", ["产品分类", "是否暴露图片", "未加载", ""])
async def test_customs_and_compliance_require_attribute_echo(monkeypatch, gap):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    form = dx.ListingForm(MagicMock())
    form.category_screenshot = AsyncMock(return_value="截图 fixture.png")
    form.attribute_gaps = AsyncMock(return_value=([], [gap]) if gap == "未加载" else ([gap] if gap else [], []))
    form.field = MagicMock(return_value=AsyncMock(count=AsyncMock(return_value=1)))
    form.choose = AsyncMock(return_value=True)
    form.fill_customs = AsyncMock(return_value={})
    form.fill_compliance = AsyncMock(return_value={})
    await form.dependent_forms(None)
    assert form.fill_customs.await_count == form.fill_compliance.await_count == int(not gap)
    if gap:
        assert gap in form.issues[-1].message
    if gap == "是否暴露图片":
        form.choose.assert_awaited_once_with(gap, "否")


@pytest.mark.asyncio
async def test_variant_controls_and_rows_wait_for_render(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    form = dx.ListingForm(MagicMock())
    swatches = AsyncMock()
    swatches.count.side_effect = [0, 3, 31]
    await form.wait_variant_rows(9, {"可选规格": swatches}, choosing=True)
    rows = {key: AsyncMock() for key in ("编码行", "重量行", "自定义名称")}
    for key, initial in zip(rows, [9, 1, 0], strict=True):
        rows[key].count.side_effect = [initial, 9]
    await form.wait_variant_rows(9, rows)
    assert all(x.count.await_count == 2 for x in rows.values())
    monkeypatch.setattr(dx, "monotonic", iter([0, 16]).__next__)
    form.category_screenshot = AsyncMock(return_value="截图 fixture.png")
    with pytest.raises(ListingIncomplete) as error:
        await form.wait_variant_rows(9, {"重量行": AsyncMock(count=AsyncMock(return_value=1))})
    assert "预期 9，实际重量行 1，截图 fixture.png" in error.value.issues[0].message


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [True, False])
async def test_category_retries_and_private_evidence(monkeypatch, tmp_path, recover):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    monkeypatch.setenv("COLLECTOR_DIANXIAOMI_ERROR_SCREENSHOTS_DIR", str(tmp_path))
    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(dx, "expect", lambda locator: AsyncMock())
    page = MagicMock()
    page.is_closed.return_value = False
    page.screenshot = AsyncMock(return_value=b"fixture")
    from app.plugin.infra.crawler.product_jobs.dianxiaomi_page import FailureScreenshots
    form = dx.ListingForm(page, FailureScreenshots("category-errors"))
    form.keep_category = True
    selected = AsyncMock()
    selected.wait_for.side_effect = [dx.BrowserTimeout("slow")] * 2 + [None if recover else dx.BrowserTimeout("slow")]
    form.category_selection = MagicMock(return_value=selected)
    if recover:
        await form.category()
        page.screenshot.assert_not_awaited()
    else:
        with pytest.raises(ListingIncomplete) as error:
            await form.category()
        message = error.value.issues[0].message
        assert "第 3 次" in message and "读取原待发布类目" in message
        evidence, = (tmp_path / "category-errors").glob("*.png")
        assert evidence.name in message and evidence.read_bytes() == b"fixture"
    assert selected.wait_for.await_count == 3

@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_forecast_reload_checks_identity(monkeypatch, changed):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(dx, "expect", lambda locator: AsyncMock())
    page = MagicMock(url="https://www.dianxiaomi.com/web/smtChoice/edit")
    page.reload = AsyncMock()
    page.dxm_activity.settle = AsyncMock()
    page.keyboard.press = AsyncMock()
    page.is_closed.return_value = False
    page.locator.return_value.first.wait_for = AsyncMock()
    form = dx.ListingForm(page)
    form.identity = ("shop", "source")
    form.verify_identity = AsyncMock(side_effect=dx.PageResultUnknown("来源变化") if changed else None)
    form.category_screenshot = AsyncMock(return_value="fixture.png")
    form.field = MagicMock(return_value=AsyncMock())
    selected = AsyncMock()
    selected.all_inner_texts.side_effect = [[], ["existing"]]
    form.category_selection = MagicMock(return_value=selected)
    dialog = page.get_by_role.return_value.filter.return_value
    dialog.count = AsyncMock(return_value=0)
    dialog.wait_for = AsyncMock(side_effect=dx.BrowserTimeout("slow"))
    form.field.return_value.get_by_text = MagicMock(return_value=AsyncMock())
    form.field.return_value.locator = MagicMock()
    if changed:
        with pytest.raises(dx.PageResultUnknown, match="来源变化"):
            await form.fill(pending_listing())
    else:
        await form.category()
    page.reload.assert_awaited_once()
    form.verify_identity.assert_awaited_once_with("shop", "source")
    assert form.category_screenshot.await_count == (2 if changed else 1)
    assert page.remove_listener.call_count == 4


@pytest.mark.asyncio
async def test_editor_quiet_second_restarts_after_category_activity(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    page = MagicMock()
    assert dx.track_editor(page)
    activity = page.dxm_activity
    overlay = AsyncMock()
    overlay.count.return_value = 0
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 1:
            req = MagicMock(url="https://www.dianxiaomi.com/api/choiceCategory/list.json")
            activity.start(req)
            activity.end(req)

    monkeypatch.setattr(dx.asyncio, "sleep", sleep)
    activity.start(MagicMock(url="https://www.dianxiaomi.com/api/notifications"))
    await activity.settle(overlay)
    assert waits == [1, 1]


def test_variant_names_ignore_unrelated_inputs_and_follow_sku_order():
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    rows = [(key, "", "") for key in ["Extra", "B", "A", "D", "C"]]
    match = dx.ListingForm.match_name_rows
    assert match(list("ABCD"), rows) == [2, 1, 4, 3]
    with pytest.raises(dx.ListingIncomplete):
        match(list("ABCD"), rows + [rows[1]])
    with pytest.raises(dx.ListingIncomplete):
        match(list("ABCD"), rows[:-1])


@pytest.mark.asyncio
async def test_bad_image_retries_only_remaining_and_restores_indexes(monkeypatch):
    dx = listing_service
    urls = [f"https://a.alicdn.com/{n}.jpg" for n in range(3)]
    exc = APIStatusError("bad", response=httpx.Response(400, request=httpx.Request("POST", "https://example.org")),
                         body={"code": "invalid_image_url", "message": "404 " + urls[1]})
    error = dx.model_status_error(exc)
    assert "404" in error.msg and urls[1] not in error.msg
    result = dx.EnglishContent(title="Test", description=None, variants=[], images=[
        dx.ImageReview(number=i, usable=True, reason="") for i in (1, 2)
    ], failures={"商品图2": "test"})
    generate = AsyncMock(return_value=result)
    monkeypatch.setattr(dx, "_english_content", generate)
    monkeypatch.setattr(dx, "missing_images", AsyncMock(return_value={2: "HTTP 404"}))
    output = await dx.english_content("Test", [], urls)
    assert generate.await_args.args[2] == [urls[0], urls[2]]
    assert [(x.number, x.usable) for x in output.images] == [(1, True), (2, False), (3, True)]
    assert output.failures["商品图3"] == "test"
    assert "404" in output.failures["商品图2"]


@pytest.mark.asyncio
async def test_single_rejected_link_isolated_without_extra_image_calls(monkeypatch):
    dx = listing_service
    generate = AsyncMock(side_effect=dx.ImageURLRejected(msg="invalid_image_url"))
    monkeypatch.setattr(dx, "_english_content", generate)
    monkeypatch.setattr(dx, "missing_images", AsyncMock(return_value={}))
    result = await dx.english_content("Test", [], ["https://a.alicdn.com/a.jpg"], image_only=True)
    assert not result.images[0].usable
    assert generate.await_count == 1

@pytest.mark.asyncio
async def test_split_failed_images_preserves_indexes_and_text(monkeypatch):
    dx = listing_service
    urls = [f"https://a.alicdn.com/{i}.jpg" for i in range(5)]
    monkeypatch.setattr(dx, "missing_images", AsyncMock(return_value={}))

    async def generate(title, names, images, **kwargs):
        if urls[2] in images:
            raise dx.ImageURLRejected(msg="bad image")
        return dx.EnglishContent(title="Title", description="Test", variants=names, images=[
            dx.ImageReview(number=i, usable=True, reason="") for i in range(1, len(images)+1)
        ])

    monkeypatch.setattr(dx, "_english_content", generate)
    result = await dx.english_content("Test", ["A"], urls)
    assert result.variants == ["A"]
    assert [i.number for i in result.images if i.usable] == [1, 2, 4, 5]


@pytest.mark.asyncio
async def test_missing_sku_image_keeps_all_skus():
    images = [dict(url=str(i), usable=i != 3, reason="原图不可用" if i == 3 else "") for i in range(9)]
    data = dict(images=images, variants=[dict(image=str(i), sku_code=str(i)) for i in range(9)],
                gallery_urls=[str(i) for i in range(5)])
    await listing_service.review_variant_images(data, [])
    assert len(data["variants"]) == 9 and len(data["gallery_urls"]) == 4
    assert data["variants"][3]["omit_image"] and data["variants"][3]["image"] is None
    assert sum(bool(v["image"]) for v in data["variants"]) == 8


@pytest.mark.asyncio
async def test_early_edit_timeout_cannot_confirm_existing_pending():
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.dianxiaomi_page import TracedPages

    adapter = SimpleNamespace(pending_fields={}, save_existing_pending=AsyncMock(
        side_effect=PageResultUnknown("编辑页加载失败")
    ), find_pending=AsyncMock(return_value="old"))
    traced = TracedPages(adapter, "test")
    shop = ClaimShop("aliexpress_full", "fixture")
    with pytest.raises(PageResultUnknown):
        await traced.save_existing_pending("https://example.org/item", shop, pending_listing(), "old")
    with pytest.raises(PageResultUnknown):
        await traced.find_pending("https://example.org/item", shop)
    adapter.find_pending.assert_not_awaited()


@pytest.mark.asyncio
async def test_gallery_preview_timeout_rechecks_before_second_upload(monkeypatch):
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    form = dx.ListingForm(MagicMock())
    module = form.page.locator.return_value
    module.count = AsyncMock(return_value=1)
    cards = module.locator.return_value
    module.get_by_text.return_value.filter.return_value.count = AsyncMock(return_value=0)
    url, uploaded = "https://example.org/1.jpg", "https://album.dianxiaomi.com/new.jpg"
    gallery = [url]
    cards.evaluate_all = AsyncMock(side_effect=lambda _: list(gallery))
    card = cards.nth.return_value
    card.locator.return_value.count = AsyncMock(return_value=0)
    card.locator.return_value.click = AsyncMock(side_effect=lambda **kw: gallery.remove(url))
    monkeypatch.setattr(dx, "expect", lambda _: SimpleNamespace(to_have_count=AsyncMock()))
    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())

    async def late(*args):
        assert url not in gallery
        gallery.append(uploaded)
        raise dx.ListingIncomplete(dx.ListingIssue(field="主图库"))

    form.upload_image = AsyncMock(side_effect=late)
    form.gallery_match = AsyncMock(side_effect=lambda u, *_: u == uploaded)
    listing = SimpleNamespace(gallery_urls=[url], unavailable_urls=[], images=[
        SimpleNamespace(url=url, translated_jpeg="test", white_background=False)
    ])
    assert await form.sync_gallery(listing) == (uploaded, None)
    form.upload_image.assert_awaited_once()
    assert not form.issues
    gallery[:] = [url]
    form.saved_images.clear()
    form.upload_image = AsyncMock(side_effect=dx.ListingIncomplete(dx.ListingIssue(field="主图库")))
    ticks = iter([0, 13])
    monkeypatch.setattr(dx, "monotonic", lambda: next(ticks))
    with pytest.raises(dx.ListingIncomplete):
        await form.sync_gallery(listing)
    form.upload_image.assert_awaited_once()
    assert gallery == []
    assert form.saved_images["gallery_unconfirmed"] == [1]
    assert "不重复上传" in form.issues[0].message
    gallery[:] = [url]
    await form.sync_gallery(listing)
    assert form.saved_images["gallery_unconfirmed"] == [1]
    form.upload_image.assert_awaited_once()


@pytest.mark.asyncio
async def test_gallery_reuses_first_translation_and_removes_duplicate(monkeypatch):
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    form = dx.ListingForm(MagicMock())
    module = form.page.locator.return_value
    module.count = AsyncMock(return_value=1)
    cards = module.locator.return_value
    original = [f"https://example.org/{i}.jpg" for i in range(4)]
    uploaded = [f"https://img.dianxiaomi.com/{i}-new.jpg" for i in range(4)]
    cards.locator.return_value.count = AsyncMock(return_value=0)  # 无选用框的编辑器
    gallery = original + [uploaded[0], uploaded[3]]
    expanded = False
    expand = module.get_by_text.return_value.filter.return_value

    async def reveal(**_):
        nonlocal expanded
        expanded = True

    expand.count = AsyncMock(side_effect=lambda: 0 if expanded else 1)
    expand.click = AsyncMock(side_effect=reveal)
    expand.wait_for = AsyncMock()
    cards.evaluate_all = AsyncMock(side_effect=lambda _: list(gallery if expanded else original))
    monkeypatch.setattr(dx, "expect", lambda _: SimpleNamespace(to_have_count=AsyncMock()))

    def nth(index):
        card = MagicMock()
        card.index = index
        card.locator.return_value.count = AsyncMock(return_value=0)
        card.locator.return_value.click = AsyncMock(side_effect=lambda **kw: gallery.pop(index))
        card.drag_to = AsyncMock(side_effect=lambda target, **kw: gallery.insert(target.index, gallery.pop(index)))
        return card

    cards.nth.side_effect = nth
    images = [SimpleNamespace(url=u, translated_jpeg=dx.base64.b64encode(bytes([i])).decode() if i < 3 else None,
                              white_background=False) for i, u in enumerate(original)]
    listing = SimpleNamespace(gallery_urls=original, unavailable_urls=[], images=images)

    async def download(url, **kwargs):
        i = uploaded.index(url)
        return SimpleNamespace(ok=True, body=AsyncMock(return_value=bytes([i % 3])), dispose=AsyncMock())

    async def upload(scope, image, issue):
        assert len(gallery) < 6
        gallery.append(uploaded[images.index(image)])
        return gallery[-1]

    form.page.request.get = AsyncMock(side_effect=download)
    form.upload_image = AsyncMock(side_effect=upload)
    for _ in range(2):
        await form.sync_gallery(listing)
        assert gallery == form.saved_images["gallery"] == uploaded[:3] + original[3:]
        assert form.saved_images["translated_primary"] == uploaded[0]
        form.saved_images.clear()
        assert not form.issues
        assert form.upload_image.await_count == 2
    expand.click.assert_awaited_once()
    module.get_by_text.assert_called_with("查看更多", exact=True)


def test_panel_short_translation_only_when_it_improves_small_type(monkeypatch):
    from PIL import Image, ImageDraw
    from app.plugin.module_product.dianxiaomi.image_translation import TextRegion, _render_caption

    labels = []
    original = ImageDraw.ImageDraw.multiline_text

    def record(draw, xy, text, **kwargs):
        labels.append((text, kwargs["font"].size))
        return original(draw, xy, text, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "multiline_text", record)
    image = Image.new("RGB", (900, 900))
    full = "You are so naughty"
    for height, short in [(220, None), (220, "So naughty!"), (800, "So naughty!")]:
        _render_caption(image, image, (50, 50, 150, 50 + height), [], full, True, short)
    assert [entry[0] for entry in labels] == [full, "So naughty!", full]
    assert labels[1][1] > labels[0][1]
    for invalid in ["中文", [], "too many words here", "Go 2"]:
        assert TextRegion(box=(0, 0, 100, 100), english=full, short_english=invalid).short_english is None
    assert TextRegion(box=(0, 0, 100, 100), english="12 cm", short_english="cm").short_english is None


def test_round_badge_erases_strokes_outside_the_model_text_box_and_preserves_rim():
    from PIL import Image, ImageDraw
    from app.plugin.module_product.dianxiaomi.image_translation import _round_badge

    source = Image.new("RGB", (170, 170), "#564837")
    draw = ImageDraw.Draw(source)
    draw.ellipse((20, 20, 149, 149), fill="#461014", outline="#c37777", width=4)
    draw.rectangle((72, 48, 106, 62), fill="#fff0d9", outline="#d46861", width=3)
    result = source.copy()
    _round_badge(result, source, (20, 20, 150, 150), "Lock", [])
    assert result.getpixel((102, 51)) == (70, 16, 20)
    assert result.getpixel((85, 21)) == source.getpixel((85, 21))
    assert result.getpixel((24, 24)) == source.getpixel((24, 24))
    assert any(result.getpixel((x, 87)) != source.getpixel((x, 87)) for x in range(55, 115))


@pytest.mark.asyncio
@pytest.mark.parametrize("button", ["保存", "保存并移入待发布"])
@pytest.mark.parametrize("condition", ["generation_failed", "fallback", "missing", "late", "changed", "ready"])
async def test_editor_never_saves_with_unreplaced_main_images(monkeypatch, button, condition):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    original = "https://example.org/chinese.jpg"
    translated = "https://album.dianxiaomi.com/english.jpg"
    listing = pending_listing().model_copy(update={
        "gallery_urls": [original],
        "localized_images": condition != "generation_failed",
        "gallery_translation_failed": condition == "generation_failed",
        "images": [SimpleNamespace(
            url=original, translated_jpeg=None if condition == "fallback" else "YQ==",
            fallback=condition == "fallback",
        )],
    })
    page = MagicMock()
    page.is_closed.return_value = False
    page.close = AsyncMock()
    form = dx.ListingForm(page)
    form.verify_identity = AsyncMock()
    form.fill = AsyncMock(return_value=({}, {}))
    form.expand_gallery = AsyncMock()
    form.wait_for_late_gallery_previews = AsyncMock(return_value=condition == "late")
    if condition in ("late", "missing"):
        form.saved_images.update(gallery_uploads={original}, gallery_unconfirmed=[1])
    form.fill_marketing = AsyncMock()
    form.save_with_dimensions = AsyncMock()
    form.category_selection = MagicMock()
    form.category_selection.return_value.count = AsyncMock(return_value=0)

    async def recover(*args, **kwargs):
        if condition == "late":
            form.saved_images["verified_gallery"] = [translated]
        else:
            form.saved_images["gallery_unconfirmed"] = [1]
        return translated, None

    form.sync_gallery = AsyncMock(side_effect=recover)
    form.selected_gallery = AsyncMock(return_value=[original if condition == "changed" else translated])
    if condition in ("ready", "changed"):
        form.saved_images["verified_gallery"] = [translated]
    monkeypatch.setattr(dx, "ListingForm", lambda *_: form)
    pages = dx.AliexpressPendingPages(page, {ALI: "fixture"})
    pages.open_editor = AsyncMock(return_value=page)

    if condition in ("ready", "late"):
        await pages._save_editor(FIRST, ALI, listing, "draft-1", button)
        form.save_with_dimensions.assert_awaited_once_with(button)
    else:
        with pytest.raises(dx.ListingIncomplete) as failure:
            await pages._save_editor(FIRST, ALI, listing, "draft-1", button)
        assert any("未保存" in issue.message for issue in failure.value.issues)
        if condition == "missing":
            assert any("额外等待 20 秒" in issue.message for issue in failure.value.issues)
        form.save_with_dimensions.assert_not_awaited()
    if condition in ("late", "missing"):
        form.wait_for_late_gallery_previews.assert_awaited_once_with(listing.images, {})
        form.sync_gallery.assert_awaited_once_with(listing, allow_upload=False, cache={})
    else:
        form.wait_for_late_gallery_previews.assert_not_awaited()


@pytest.mark.asyncio
async def test_wait_for_late_gallery_previews_checks_bytes_until_new_card_appears(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    form = dx.ListingForm(MagicMock())
    original = "https://example.org/source.jpg"
    translated = "https://album.dianxiaomi.com/translated.jpg"
    cards = form.page.locator.return_value
    form.expand_gallery = AsyncMock(return_value=cards)
    cards.evaluate_all = AsyncMock(side_effect=[[original], [original, translated]])
    form.gallery_match = AsyncMock(side_effect=lambda url, image, cache: url == translated)
    form.upload_image = AsyncMock()
    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    assert await form.wait_for_late_gallery_previews([SimpleNamespace(url=original)], {})
    assert cards.evaluate_all.await_count == 2
    assert form.expand_gallery.await_count == 2
    form.upload_image.assert_not_awaited()


@pytest.mark.asyncio
async def test_saved_gallery_waits_for_cards_and_reports_readback_failure(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    form = dx.ListingForm(MagicMock())
    old = ["https://img.dianxiaomi.com/main.jpg"]
    current = ["https://img.dianxiaomi.com/main.jpg?preview=1"]
    form.saved_images.update(gallery_guard=True, verified_gallery=old)
    cards = form.page.locator.return_value.locator.return_value
    cards.first.locator.return_value.wait_for = AsyncMock()
    form.wait_for_gallery_readback = AsyncMock(return_value=cards)
    form.selected_gallery = AsyncMock(side_effect=[[], current])
    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    await form.check_gallery_before_save(readback=True)
    assert form.selected_gallery.await_count == 2

    form.selected_gallery = AsyncMock(return_value=[])
    with pytest.raises(ListingIncomplete) as error:
        await form.check_gallery_before_save(readback=True)
    assert "已找到待发布记录" in error.value.issues[0].message


@pytest.mark.asyncio
async def test_gallery_readback_waits_for_stable_image_urls(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    form = dx.ListingForm(MagicMock())
    locator = form.page.locator.return_value
    locator.first.wait_for = AsyncMock()
    locator.count = AsyncMock(return_value=0)
    cards = locator.locator.return_value
    cards.first.locator.return_value.wait_for = AsyncMock()
    preview = "https://img.dianxiaomi.com/chosen.jpg"
    cards.evaluate_all = AsyncMock(side_effect=[[""], [preview], [preview]])
    form.expand_gallery = AsyncMock(return_value=cards)
    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())

    assert await form.wait_for_gallery_readback() is cards
    assert cards.evaluate_all.await_count == 3
    assert locator.first.wait_for.await_count == 3


@pytest.mark.asyncio
async def test_pending_gallery_repair_does_not_compare_while_editor_is_loading():
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    form = dx.ListingForm(MagicMock())
    form.wait_for_gallery_readback = AsyncMock(side_effect=PageResultUnknown("图库仍在加载"))
    form.gallery_match = AsyncMock()
    form.sync_gallery = AsyncMock()
    with pytest.raises(PageResultUnknown, match="图库仍在加载"):
        await form.reconcile_saved_gallery(pending_listing(), {})
    form.gallery_match.assert_not_awaited()
    form.sync_gallery.assert_not_awaited()


def test_gallery_mismatch_reports_extra_card_and_wrong_positions():
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import ListingForm

    detail = ListingForm.gallery_mismatch(["a", "b", "c", "d"], ["a", "c", "b", "old", "d"])
    assert detail == "计划 4 张，页面选用 5 张，当前顺序：1、3、2、额外图、4，差异位置：2、3、4、5"


@pytest.mark.asyncio
async def test_save_guard_unchecks_a_dead_card_reselected_after_gallery_update():
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    form = dx.ListingForm(MagicMock())
    dead = "https://cbu01.alicdn.com/dead.jpg"
    valid = [f"https://img.dianxiaomi.com/{n}.jpg" for n in range(4)]
    entries = [[url, True] for url in [*valid[:2], dead, *valid[2:]]]
    cards = MagicMock()
    cards.evaluate_all = AsyncMock(side_effect=lambda _: [list(entry) for entry in entries])
    form.expand_gallery = AsyncMock(return_value=cards)
    form.selected_gallery = AsyncMock(side_effect=lambda _: [
        url for url, selected in entries if selected
    ])
    form.saved_images.update(gallery_guard=True, verified_gallery=valid, gallery_rejected=["dead.jpg"])

    async def uncheck(_cards, index, enabled, _count):
        assert index == 2 and not enabled
        entries[index][1] = False

    form.set_gallery_card = AsyncMock(side_effect=uncheck)
    await form.check_gallery_before_save()
    form.set_gallery_card.assert_awaited_once_with(cards, 2, False, 5)
    assert [url for url, selected in entries if selected] == valid


@pytest.mark.asyncio
async def test_customs_values_reads_existing_rate_code_outside_nested_form():
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    form = dx.ListingForm(MagicMock())
    field = MagicMock()
    field.locator.return_value.evaluate_all = AsyncMock(return_value={})
    field.inner_text = AsyncMock(return_value="海关监管属性\n税率代码： 1234567890 查询税率详情")
    assert await form.customs_values(field) == {"税率代码": ["1234567890"]}


@pytest.mark.asyncio
async def test_gallery_requests_back_off_repeated_404_and_preserve_broken_slot_identity():
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    form = dx.ListingForm(MagicMock())
    source = "https://cbu01.alicdn.com/source.jpg"
    white = "https://cbu01.alicdn.com/white.jpg"
    dead = "https://album.dianxiaomi.com/dead.jpg"
    image = SimpleNamespace(url=source, translated_jpeg="YQ==")
    listing = SimpleNamespace(gallery_urls=[source, white], images=[image])
    form.page.request.get = AsyncMock(return_value=SimpleNamespace(
        ok=False, status=404, dispose=AsyncMock(),
    ))
    assert await form.identify_broken_gallery_source(listing, [dead, white], cache={}) == {source: dead}
    assert await form.gallery_match(dead, image, {}) is None
    form.page.request.get.assert_awaited_once()
    assert await form.identify_broken_gallery_source(
        listing, [dead, "https://cbu01.alicdn.com/other.jpg"], cache={}
    ) == {}


@pytest.mark.asyncio
async def test_pending_write_timeout_reports_last_editor_stage():
    from app.plugin.infra.crawler.product_jobs.dianxiaomi_page import TracedPages
    from app.plugin.module_product.dianxiaomi_workflow import PageResultUnknown

    async def stalled():
        import asyncio
        await asyncio.sleep(10)

    adapter = SimpleNamespace(editor_stage="核对第 2/4 张主图", pending_fields={})
    pages = TracedPages(adapter, "timeout-test")
    pages._budget = lambda *_: 0.01
    with pytest.raises(PageResultUnknown, match="最后执行步骤为核对第 2/4 张主图"):
        await pages._step("补写待发布", FIRST, ALI, stalled)


@pytest.mark.asyncio
async def test_existing_gallery_replaces_sole_proven_404_card(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    form = dx.ListingForm(MagicMock())
    form.existing_pending = True
    original = "https://cbu01.alicdn.com/original.jpg"
    other = "https://cbu01.alicdn.com/other-source.jpg"
    white = "https://cbu01.alicdn.com/white.jpg"
    lost = "https://fixture.dianxiaomi.com/lost.jpg"
    healthy = "https://fixture.dianxiaomi.com/healthy.jpg"
    restored = "https://fixture.dianxiaomi.com/restored.jpg"
    sources = [lost, healthy, white]
    module = form.page.locator.return_value
    module.count = AsyncMock(return_value=1)
    cards = module.locator.return_value
    module.get_by_text.return_value.filter.return_value.count = AsyncMock(return_value=0)
    form.page.locator.side_effect = lambda selector: cards if " .img-list" in selector else module
    cards.evaluate_all = AsyncMock(side_effect=lambda _: list(sources))
    monkeypatch.setattr(dx, "expect", lambda _: SimpleNamespace(to_have_count=AsyncMock()))

    def nth(index):
        card = MagicMock()
        card.index = index
        card.locator.return_value.count = AsyncMock(return_value=0)
        card.locator.return_value.click = AsyncMock(side_effect=lambda **kw: sources.pop(index))
        card.drag_to = AsyncMock(side_effect=lambda target, **kw: sources.insert(target.index, sources.pop(index)))
        return card

    cards.nth.side_effect = nth

    async def download(url, **kwargs):
        body = {healthy: b"b", restored: b"a"}.get(url)
        return SimpleNamespace(ok=body is not None, status=200 if body is not None else 404,
                               body=AsyncMock(return_value=body), dispose=AsyncMock())

    form.page.request.get = AsyncMock(side_effect=download)

    async def upload(scope, cards, image, issue, cache):
        assert image.url == original and lost not in sources
        sources.append(restored)
        assert await form.gallery_match(restored, image, cache)
        return restored

    form.upload_gallery_once = AsyncMock(side_effect=upload)
    listing = dx.PendingListing(gallery_urls=[original, other, white], localized_images=True, variants=[],
        images=[{"url": original, "translated_jpeg": "YQ=="},
                {"url": other, "translated_jpeg": "Yg=="}])
    assert await form.sync_gallery(listing) == (restored, None)
    await form.require_gallery_replacement(listing)
    assert sources == [restored, healthy, white]
    assert sum(call.args[0] == lost for call in form.page.request.get.await_args_list) == 1
    form.upload_gallery_once.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("recovers", [True, False])
async def test_capture_recovers_from_late_home_redirect_without_waiting_on_home(recovers):
    from app.plugin.infra.crawler.product_jobs.dianxiaomi_page import CAPTURE_PATH, ORIGIN, DianxiaomiPages

    page = MagicMock()
    box = page.get_by_placeholder.return_value
    box.click = AsyncMock()
    page.locator.return_value.wait_for = AsyncMock()

    async def direct_nav(url, **kwargs):
        assert url == ORIGIN + CAPTURE_PATH
        page.url = url

    async def show_input():
        if box.is_visible.await_count == 1 or not recovers:
            page.url = ORIGIN + "/web/home"
            return False
        return True

    page.goto = AsyncMock(side_effect=direct_nav)
    box.is_visible = AsyncMock(side_effect=show_input)
    adapter = DianxiaomiPages(page, {})
    if recovers:
        await adapter._capture_page()
        box.click.assert_awaited_once_with(trial=True)
    else:
        with pytest.raises(PageOperationFailed, match="/web/home"):
            await adapter._capture_page()
        box.click.assert_not_awaited()
    assert page.goto.await_count == 2


@pytest.mark.parametrize(("reason", "expected"), [
    ("invalid circular badge", "圆形徽章外框无效"),
    ("text lies outside the circular badge", "文字框超出"),
    ("circular badge overlaps another text region", "其他文字框重叠"),
    ("circular badge background is not uniform enough", "圆内底色不均匀"),
    ("circular badge text strokes not detected", "未找到可清除的文字笔画"),
    ("translation does not fit circular badge", "圆内可用空间放不下英文译文"),
    ("text box overlaps protected artwork", "需要保留的字样或图案重叠"),
])
def test_listing_reports_specific_badge_and_overlap_errors(reason, expected):
    assert expected in listing_service._image_failure_reason(ValueError(reason))


@pytest.mark.asyncio
async def test_empty_category_mapping_reopens_same_claim_without_reclaim(monkeypatch):
    import asyncio

    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    page = MagicMock()
    row = page.locator.return_value.and_.return_value.filter.return_value
    row.count = AsyncMock(return_value=1)
    row.get_attribute = AsyncMock(return_value="claim-42")
    row.get_by_text.return_value.click = AsyncMock()
    editors = [MagicMock(), MagicMock()]
    events = []
    for editor in editors:
        editor.url = "https://www.dianxiaomi.com/web/modifyCategory"
        editor.close = AsyncMock()
        editor.wait_for_url = AsyncMock()
        event = MagicMock()
        event.value = asyncio.Future()
        event.value.set_result(editor)
        event.is_done.return_value = True
        manager = AsyncMock()
        manager.__aenter__.return_value = event
        events.append(manager)
    page.context.expect_page.side_effect = events
    empty = dx.CategoryProductNotLoaded(dx.ListingIssue(field="分类对应"))
    monkeypatch.setattr(dx, "prepare_category", AsyncMock(side_effect=[empty, "mapped"]))
    monkeypatch.setattr(dx, "next_editor", AsyncMock(return_value=editors[1]))
    monkeypatch.setattr(dx, "watch_notices", AsyncMock())
    pages = dx.AliexpressPendingPages(page, {ALI: "fixture"})
    pages._source_rows = MagicMock(return_value=page.locator.return_value)
    pages.capture_many = AsyncMock()
    pages.claim_many = AsyncMock()
    assert await pages.open_editor(FIRST, ALI, "claim-42", pending_listing()) is editors[1]
    assert row.get_attribute.await_args_list == [call("rowid"), call("rowid")]
    assert row.get_by_text.return_value.click.await_count == 2
    editors[0].close.assert_awaited_once()
    dx.next_editor.assert_awaited_once_with(editors[1])
    pages.capture_many.assert_not_awaited()
    pages.claim_many.assert_not_awaited()


def test_unframed_caption_adds_panel_and_leaves_protected_artwork():
    from PIL import Image, ImageDraw
    from app.plugin.module_product.dianxiaomi.image_translation import _render_caption

    source = Image.new("RGB", (350, 220), "#84644f")
    draw = ImageDraw.Draw(source)
    for x in range(0, 350, 11):
        draw.line((x, 0, x, 219), fill="#94735a", width=2)
    draw.rectangle((53, 72, 70, 120), fill="#fbefb8", outline="#641a20", width=4)
    draw.rectangle((97, 72, 115, 120), fill="#fbefb8", outline="#641a20", width=4)
    draw.ellipse((139, 85, 155, 104), fill="#ff9900")
    image = source.copy()
    box = (51, 69, 127, 126)
    protected = (136, 82, 158, 107)
    _render_caption(image, source, box, [box, protected], "OK", False)
    assert image.getpixel((25, 55)) == source.getpixel((25, 55))
    assert image.getpixel((84, 55))[0] > 180
    assert image.getpixel((60, 67)) == (53, 25, 29)
    assert image.crop(protected).tobytes() == source.crop(protected).tobytes()
    assert image.getpixel((61, 117)) != source.getpixel((61, 117))


def test_original_caption_frame_preserves_border_and_erases_only_ink():
    from PIL import Image, ImageDraw
    from app.plugin.module_product.dianxiaomi.image_translation import _render_caption

    source = Image.new("RGB", (350, 220), "white")
    draw = ImageDraw.Draw(source)
    draw.rounded_rectangle((25, 40, 320, 170), radius=24, fill="#172a40", outline="#fae2b2", width=4)
    draw.rectangle((62, 80, 92, 130), fill="#fff5d1", outline="#7c181a", width=4)
    image = source.copy()
    box = (60, 78, 95, 132)
    _render_caption(image, source, box, [box], "OK", False, frame=(35, 50, 310, 160))
    assert image.crop((25, 40, 321, 50)).tobytes() == source.crop((25, 40, 321, 50)).tobytes()
    assert image.getpixel((70, 120)) == source.getpixel((48, 120))
    assert image.getpixel((32, 106)) == source.getpixel((32, 106))


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [True, False])
async def test_customs_retry_targets_inline_summary(monkeypatch, success):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    shots = SimpleNamespace(before=AsyncMock(return_value=b"before"), failed=AsyncMock())
    form = dx.ListingForm(MagicMock(), shots)
    form.page.keyboard.press = AsyncMock()
    form.field = MagicMock()
    field = form.field.return_value
    control = field.get_by_role.return_value
    control.count = AsyncMock(return_value=1)
    control.is_checked = AsyncMock(return_value=True)
    control.click = AsyncMock()
    control.inner_text = AsyncMock(return_value="更新海关监管")
    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    form.customs_values = AsyncMock(side_effect=[{}] * 15 + (
        [{"税率代码": ["123456"], "其他": ["临时"]}] if success else [{}] * 12))
    result = await form.attempt("海关监管属性", form.fill_customs, None)
    assert control.click.await_count == 2
    shots.before.assert_awaited_once_with(form.page, target=field)
    if success:
        assert result == {"税率代码": ["123456"]}
        shots.failed.assert_not_awaited()
    else:
        assert result is None and "税率代码" in form.issues[0].message
        shots.failed.assert_awaited_once_with(form.page, "海关监管属性", b"before", target=field)


def test_split_adjacent_caption_margins_and_clear_missed_final_glyph():
    from PIL import Image, ImageDraw
    from app.plugin.module_product.dianxiaomi.image_translation import (
        TextRegion, _render_caption, _split_caption_margins,
    )

    boxes = [(20, 10, 100, 175), (90, 10, 170, 205)]
    regions = [TextRegion(source="标题", english="Title", box=box, backdrop="panel") for box in boxes]
    _split_caption_margins(regions, boxes)
    assert boxes[0][2] == boxes[1][0] == 95
    source = Image.new("RGB", (350, 300), "#171717")
    draw = ImageDraw.Draw(source)
    draw.rectangle((246, 237, 269, 273), fill="white")
    draw.ellipse((284, 244, 300, 260), fill="white")
    image = source.copy()
    occupied = boxes.copy()
    for box in boxes:
        _render_caption(image, source, box, occupied, "Title", True)
    box = (75, 237, 218, 273)
    _render_caption(image, source, box, [box], "OK", False, frame=(30, 225, 318, 285))
    assert image.crop((246, 237, 270, 274)).getextrema() == ((23, 23),) * 3
    assert image.getpixel((291, 251)) == (255, 255, 255)


@pytest.mark.parametrize("left,right,axis", [
    ((20, 10, 150, 220), (70, 10, 190, 220), 0),
    ((20, 10, 190, 220), (20, 10, 190, 220), 0),
    ((20, 10, 190, 150), (20, 60, 190, 220), 1),
    ((20, 10, 190, 220), (20, 10, 190, 220), 1),
])
def test_overlapping_captions_both_render(left, right, axis):
    from PIL import Image
    from app.plugin.module_product.dianxiaomi.image_translation import (
        TextRegion, _render_caption, _split_caption_margins,
    )

    boxes = [left, right]
    regions = [TextRegion(source="标题", english=word, box=box, backdrop="panel",
                          orientation="horizontal" if axis else "vertical")
               for word, box in zip(("First", "Next"), boxes)]
    _split_caption_margins(regions, boxes)
    assert boxes[0][axis+2] == boxes[1][axis]
    source = Image.new("RGB", (220, 240), "black")
    image = source.copy()
    occupied = boxes.copy()
    for region, box in zip(regions, boxes):
        _render_caption(image, source, box, occupied, region.english, not axis)
    for box in boxes:
        assert image.crop(box).getextrema()[0][1] > 245


@pytest.mark.asyncio
async def test_add_customs_accepts_new_inline_code_without_modal(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    form = dx.ListingForm(MagicMock())
    form.field = MagicMock()
    control = form.field.return_value.get_by_role.return_value
    control.count = AsyncMock(return_value=1)
    control.is_checked = AsyncMock(return_value=True)
    control.inner_text = AsyncMock(return_value="添加海关监管")
    control.click = AsyncMock()
    form.page.locator.return_value.count = AsyncMock(return_value=0)
    dialog = form.page.locator.return_value.filter.return_value
    dialog.count = AsyncMock(return_value=0)
    form.customs_values = AsyncMock(side_effect=[{}, {}, {"税率代码": ["1234567890"]}])
    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    assert await form.fill_customs(None) == {"税率代码": ["1234567890"]}
    control.click.assert_awaited_once()
    dialog.wait_for.assert_not_called()


def test_caption_diagnostics_save_actual_layout_without_changing_output(tmp_path):
    import base64
    import json
    from io import BytesIO
    from PIL import Image
    from app.plugin.module_product.dianxiaomi.image_translation import TextRegion, replace_text

    buffer = BytesIO()
    Image.new("RGB", (600, 400), "gray").save(buffer, "PNG")
    raw = buffer.getvalue()
    regions = [TextRegion(box=box, source="文字", english="Text", backdrop="panel", orientation="vertical")
               for box in [(100, 100, 400, 700), (300, 100, 600, 700)]]
    expected = replace_text(raw, regions)
    assert replace_text(raw, regions, diagnostic=tmp_path) == expected
    folder, = tmp_path.iterdir()
    assert (folder / "original.png").read_bytes() == raw
    assert (folder / "translated.jpg").read_bytes() == base64.b64decode(expected)
    rows = json.loads((folder / "coordinates.json").read_text("utf8"))["regions"]
    assert rows[0]["model"]["box"] == [100, 100, 400, 700]
    assert rows[0]["model_box_px"] == [60, 40, 240, 280]
    assert rows[0]["split_box_px"][2] == rows[1]["split_box_px"][0] == 210
    for row in rows:
        x, y, r, b = row["draw_box_px"]
        lft, top, right, bottom = row["text_box_px"]
        assert x <= lft < right <= r and y <= top < bottom <= b
    assert replace_text(raw, regions, diagnostic=folder / "original.png") == expected


def test_caption_diagnostics_only_windows_dev(monkeypatch, tmp_path):
    import os

    monkeypatch.setenv("ENVIRONMENT", "prod")
    assert listing_service._dev_image_folder("a" * 32, 1) is None
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setattr(listing_service.settings, "ENVIRONMENT", "dev")
    assert listing_service._dev_image_folder("../outside", 1) is None
    config = SimpleNamespace(COLLECTOR_DIANXIAOMI_ERROR_SCREENSHOTS_DIR="")
    monkeypatch.setattr(listing_service, "capture_settings", lambda: config)
    assert listing_service._dev_image_folder("a" * 32, 1) is None
    config.COLLECTOR_DIANXIAOMI_ERROR_SCREENSHOTS_DIR = str(tmp_path)
    folder = listing_service._dev_image_folder("a" * 32, 1)
    if os.name == "nt":
        assert folder == tmp_path / "aaaaaaaa/images/product-01"
    else:
        assert folder is None


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_upload_diagnostics_capture_only_safe_metadata(tmp_path, monkeypatch, enabled):
    import json
    from app.plugin.infra.crawler.product_jobs.dianxiaomi_page import FailureScreenshots
    from app.plugin.infra.crawler.product_jobs.upload_diagnostics import UploadTrace

    monkeypatch.setenv("COLLECTOR_DIANXIAOMI_ERROR_SCREENSHOTS_DIR", str(tmp_path) if enabled else " ")
    shots = FailureScreenshots("a" * 32)
    page, target = MagicMock(), MagicMock()
    target.count = AsyncMock(return_value=1)
    target.screenshot = AsyncMock(return_value=b"jpeg")
    async with UploadTrace(shots, page, target, "主图库-2") as trace:
        await trace.shot("01-before")
        if enabled:
            for method, key in [("POST", "getSign.json"), ("PUT", "private.jpg"), ("POST", "cosDxmCallBack.json")]:
                request = MagicMock(method=method, url="https://example.org/" + key + "?token=secret")
                trace.request(request)
                trace.response(SimpleNamespace(request=request, status=200,
                                               json=AsyncMock(return_value={"code": 0, "token": "secret"})))
            request = MagicMock(method="PUT", url="https://example.org/private", failure="net::ERR_FAILED secret")
            trace.request(request)
            trace.failed(request)
        await trace.shot("02-selected")
    if not enabled:
        page.on.assert_not_called()
        target.screenshot.assert_not_awaited()
        assert not list(tmp_path.iterdir())
        return
    assert page.remove_listener.call_count == 3
    path, = (tmp_path / "aaaaaaaa/uploads").iterdir()
    assert len(list(path.glob("*.jpg"))) == 3
    events = (path / "events.jsonl").read_text("utf8")
    assert "secret" not in events and "private" not in events
    rows = [json.loads(line) for line in events.splitlines()]
    assert any(row.get("stage") == "回调" and row.get("code") == "0" for row in rows)
    assert any(row.get("error") == "net::ERR_FAILED" for row in rows)
    assert rows[-1]["requests"] == 4


@pytest.mark.asyncio
async def test_add_customs_delayed_modal_after_code(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    form = dx.ListingForm(MagicMock())
    form.field = MagicMock()
    control = form.field.return_value.get_by_role.return_value
    control.count = AsyncMock(return_value=1)
    control.is_checked = AsyncMock(return_value=True)
    control.inner_text = AsyncMock(return_value="添加海关监管")
    control.click = AsyncMock()
    form.page.locator.return_value.count = AsyncMock(return_value=1)
    dialog = form.page.locator.return_value.filter.return_value
    dialog.count = AsyncMock(side_effect=[0, 0, 0, 1, 1])
    dialog.locator.return_value.filter.return_value.all = AsyncMock(return_value=[])
    confirm = dialog.get_by_role.return_value
    confirm.click = AsyncMock()
    summary = {"税率代码": ["1234567890"]}
    form.customs_values = AsyncMock(side_effect=[{}, {}, summary, summary])
    monkeypatch.setattr(dx.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(dx, "expect", lambda _: MagicMock(not_to_be_visible=AsyncMock()))
    assert await form.fill_customs(None) == summary
    control.click.assert_awaited_once()
    confirm.click.assert_awaited_once()


@pytest.mark.asyncio
async def test_ordered_mixed_gallery_uploads_and_rechecks_without_drag():
    from types import SimpleNamespace
    from app.plugin.infra.crawler.product_jobs import aliexpress_pending as dx

    form = dx.ListingForm(MagicMock())
    urls = [f"https://img.alicdn.com/{n}.jpg" for n in range(5)]
    images = [dx.ListingImage(url=u, translated_jpeg="YQ==" if n < 2 else None)
              for n, u in enumerate(urls)]
    listing = SimpleNamespace(gallery_urls=urls, unavailable_urls=[], images=images)
    cards = MagicMock()
    entries = list(reversed(urls))
    selected = set(entries)
    cards.evaluate_all = AsyncMock(side_effect=lambda _: list(entries))
    cards.locator.return_value.count = AsyncMock(return_value=5)
    form.expand_gallery = AsyncMock(return_value=cards)
    form.selected_gallery = AsyncMock(side_effect=lambda _: [u for u in entries if u in selected])
    form.set_gallery_card = AsyncMock(side_effect=lambda _, n, enable, count:
                                     (selected.add if enable else selected.discard)(entries[n]))
    copies = {}

    async def upload(module, gallery, image, issue, cache):
        if not copies:
            assert not selected
        url = f"https://album.dianxiaomi.com/copy-{len(copies)}.jpg"
        entries.append(url)
        copies[image.url] = url
        return url

    form.upload_gallery_once = AsyncMock(side_effect=upload)
    form.gallery_match = AsyncMock(side_effect=lambda url, img, _: copies.get(img.url) == url)
    await form.sync_gallery(listing)
    assert list(copies) == urls
    assert form.saved_images["verified_gallery"] == list(copies.values())
    await form.sync_gallery(listing, allow_upload=False)
    assert form.saved_images["verified_gallery"] == list(copies.values())
    assert form.upload_gallery_once.await_count == 5
    cards.nth.return_value.drag_to.assert_not_called()
