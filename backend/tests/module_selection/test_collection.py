from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.plugin.module_selection.collection import service
from app.plugin.module_selection.collection.browser import EdgeBrowser
from app.plugin.module_selection.collection.schema import CollectionRequest


def card(asin="A000000001", price="$12.30"):
    return {"asin": asin, "title": "Sample A", "price_raw": price, "rating_raw": "4.5 out of 5 stars", "reviews_raw": "1,234"}


def page(cards, has_next=False, blocked=None):
    return {"blocked": blocked, "delivery": "New York 10001", "cards": cards, "has_next": has_next}


@pytest.fixture
def fake_browser(monkeypatch):
    monkeypatch.setattr(service, "verify_delivery", AsyncMock(return_value="New York 10001"))
    monkeypatch.setattr(service.asyncio, "sleep", AsyncMock())
    return AsyncMock()


def test_normalization_preserves_missing_and_usd():
    product = service.normalize_product(card())
    assert product.price == Decimal("12.30")
    assert product.currency == "USD"
    assert product.rating == 4.5
    assert product.review_count == 1234
    assert product.rank_raw is None
    assert "rank_raw" in product.missing_fields


@pytest.mark.parametrize("price", ["CNY 123.45", "EUR 12.30", "", None])
def test_other_currency_is_not_silently_usd(price):
    product = service.normalize_product(card(price=price))
    assert product.price is None
    assert product.currency is None


@pytest.mark.parametrize("values", [{"keyword": " "}, {"keyword": "x", "max_pages": 4}, {"keyword": "x", "max_products": 21}, {"keyword": "x", "postal_code": "abc"}])
def test_collection_is_bounded(values):
    with pytest.raises(ValidationError):
        CollectionRequest(**values)


async def test_deduplicates_pages_and_retains_detail_failures(fake_browser):
    second = card("A000000002")
    fake_browser.evaluate.side_effect = [
        page([card()], has_next=True),
        page([card(), second]),
        {**page([]), "detail": card()},
        {**page([]), "detail": card("A000000003")},
    ]
    result = await service.collect(CollectionRequest(keyword="sample", max_products=3), fake_browser)
    assert result.status == "partial"
    assert result.pages_collected == 2
    assert [product.asin for product in result.products] == ["A000000001", "A000000002"]
    assert result.products[0].detail_status == "completed"
    assert result.products[1].detail_status == "failed"
    assert result.issues[0].asin == "A000000002"


async def test_closed_browser_stops_remaining_details_and_keeps_search_results(fake_browser):
    failure = RuntimeError('Browser navigation failed')
    failure.__cause__ = RuntimeError('Target page, context or browser has been closed')
    fake_browser.navigate.side_effect = [None, failure, failure, failure]
    fake_browser.evaluate.side_effect = [page([card(), card('A000000002'), card('A000000003')])]
    result = await service.collect(CollectionRequest(keyword='sample', max_products=3), fake_browser)
    assert result.status == 'partial' and len(result.products) == 3
    assert len(result.issues) == 1 and result.issues[0].code == 'browser_closed'
    assert fake_browser.navigate.await_count == 2
    assert result.products[1].detail_status == 'not_requested'


async def test_blocked_second_page_preserves_first_page(fake_browser):
    fake_browser.evaluate.side_effect = [page([card()], has_next=True), page([], blocked="captcha")]
    result = await service.collect(CollectionRequest(keyword="sample"), fake_browser)
    assert result.status == "partial"
    assert len(result.products) == 1
    assert result.issues[0].code == "captcha"


async def test_detail_missing_values_keep_search_evidence_and_source(fake_browser):
    detail = {**card(), "price_raw": None, "rating_raw": None, "reviews_raw": None}
    fake_browser.evaluate.side_effect = [page([card()]), {**page([]), "detail": detail}]
    result = await service.collect(CollectionRequest(keyword="sample", max_products=1), fake_browser)
    product, = result.products
    assert product.detail_status == "completed"
    assert product.price == Decimal("12.30") and product.rating == 4.5 and product.review_count == 1234
    assert product.field_sources["price"] == product.field_sources["rating"] == product.field_sources["review_count"] == "search"
    assert product.raw_fields["rating_raw"] == "4.5 out of 5 stars"


async def test_first_search_is_reused_after_delivery_confirmation(fake_browser):
    fake_browser.evaluate.side_effect = [page([card()]), {**page([]), "detail": card()}]
    result = await service.collect(CollectionRequest(keyword="sample", max_products=1), fake_browser)
    assert result.status == "completed"
    assert [call.args[0] for call in fake_browser.navigate.await_args_list] == [
        service.search_url("sample", 1), "https://www.amazon.com/dp/A000000001?language=en_US&currency=USD",
    ]


async def test_cursor_resumes_truncated_page_then_advances(fake_browser):
    cards = [card("A000000001"), card("A000000002"), card("A000000003")]
    fake_browser.evaluate.side_effect = [page(cards, has_next=True), {**page([]), "detail": cards[0]}]
    first = await service.collect(CollectionRequest(keyword="sample", max_products=1), fake_browser)
    assert first.next_page == 1 and not first.search_exhausted
    fake_browser.evaluate.side_effect = [page(cards), {**page([]), "detail": cards[1]}, {**page([]), "detail": cards[2]}]
    second = await service.collect(CollectionRequest(keyword="sample", max_products=2,
                                   exclude_product_ids=["A000000001"]), fake_browser)
    assert [p.asin for p in second.products] == ["A000000002", "A000000003"]
    assert second.next_page == 2 and second.search_exhausted


async def test_cursor_skips_seen_page_and_honors_page_ceiling(fake_browser):
    fake_browser.evaluate.side_effect = [page([card()], has_next=True), page([card("A000000002")]),
                                         {**page([]), "detail": card("A000000002")}]
    result = await service.collect(CollectionRequest(keyword="sample", start_page=4,
                                   exclude_product_ids=["A000000001"]), fake_browser)
    assert result.pages_collected == 2 and result.next_page == 6 and result.search_exhausted
    assert fake_browser.navigate.await_args_list[0].args[0] == service.search_url("sample", 4)
    assert fake_browser.navigate.await_args_list[1].args[0] == service.search_url("sample", 5)
    fake_browser.evaluate.side_effect = [page([card()], has_next=True)]
    result = await service.collect(CollectionRequest(keyword="sample", start_page=100,
                                   exclude_product_ids=["A000000001"]), fake_browser)
    assert result.pages_collected == 1 and result.next_page == 101 and result.search_exhausted


async def test_unverified_delivery_produces_no_products(fake_browser, monkeypatch):
    monkeypatch.setattr(service, "verify_delivery", AsyncMock(side_effect=service.CollectionBlocked("delivery_unverified", "未确认")))
    result = await service.collect(CollectionRequest(keyword="sample"), fake_browser)
    assert result.status == "blocked"
    assert not result.delivery_verified
    assert result.products == []
    fake_browser.evaluate.assert_not_called()


async def test_delivery_confirmation_without_country_label_reloads_and_verifies(monkeypatch):
    import asyncio

    original_timeout, original_sleep = asyncio.timeout, asyncio.sleep

    async def yield_once(*args):
        await original_sleep(0)

    monkeypatch.setattr(service.asyncio, "sleep", yield_once)
    monkeypatch.setattr(service.asyncio, "timeout", lambda seconds: original_timeout(0.05))

    class DeliveryBrowser:
        timeout = 1
        reloaded = False

        async def navigate(self, url):
            assert url == "https://www.amazon.com/"
            self.reloaded = True

        async def evaluate(self, expression):
            if expression == service.EXTRACT:
                return {"blocked": None, "delivery": "New York 10001" if self.reloaded else "China"}
            if expression == "location.href":
                return "https://www.amazon.com/"
            if "a-popover-inner" in expression:
                return "You are now shipping to New York 10001"
            return True

    browser = DeliveryBrowser()
    assert await service.verify_delivery(browser, "10001") == "New York 10001"
    assert browser.reloaded


async def test_delivery_timeout_is_explicitly_blocked(monkeypatch):
    monkeypatch.setattr(service, "_verify_delivery", AsyncMock(side_effect=TimeoutError))
    with pytest.raises(service.CollectionBlocked) as error:
        await service.verify_delivery(AsyncMock(), "10001")
    assert error.value.code == "delivery_unverified"


async def test_changed_delivery_stops_detail_processing(fake_browser):
    fake_browser.evaluate.side_effect = [page([card()]), {"blocked": None, "delivery": "China"}]
    result = await service.collect(CollectionRequest(keyword="sample", max_products=1), fake_browser)
    assert result.status == "partial"
    assert result.products[0].detail_status == "blocked"
    assert result.issues[0].code == "delivery_changed"


@pytest.mark.parametrize("changed_page, restored", [("search", True), ("detail", True), ("detail", False)])
async def test_changed_delivery_attempts_once_and_checks_fresh_page(fake_browser, changed_page, restored):
    class Browser:
        navigate = AsyncMock()
        configure_delivery = AsyncMock()

    search = page([card()])
    detail = {**page([]), "detail": card(price="$19.00")}
    if changed_page == "search":
        snapshots = [{**search, "delivery": "China"}, search, detail]
    else:
        snapshots = [search, {**detail, "delivery": "China"}, detail if restored else {**detail, "delivery": "China"}]
    browser = Browser()
    browser.evaluate = AsyncMock(side_effect=snapshots)
    request = CollectionRequest(keyword="sample", max_products=1)

    result = await service.collect(request, browser)

    browser.configure_delivery.assert_awaited_once_with(browser, "10001")
    reloaded_url = service.entry_url(request) if changed_page == "search" else browser.navigate.await_args_list[1].args[0]
    assert browser.navigate.await_args_list[1 if changed_page == "search" else 2].args == (reloaded_url,)
    if restored:
        assert result.status == "completed"
        assert result.products[0].price == Decimal("19.00")
    else:
        assert result.issues[0].code == "delivery_changed"
        assert result.products[0].price == Decimal("12.30")


async def test_wrong_currency_pauses_collection(fake_browser):
    fake_browser.evaluate.return_value = page([card(price="CNY 123.45")])
    result = await service.collect(CollectionRequest(keyword="sample"), fake_browser)
    assert result.status == "partial"
    assert result.products[0].currency is None
    assert result.issues[0].code == "currency_unverified"


async def test_navigation_waits_for_new_document(monkeypatch):
    browser = EdgeBrowser()
    browser.command = AsyncMock(
        side_effect=[
            {"loaderId": "new"},
            {"frameTree": {"frame": {"loaderId": "old"}}},
            {"frameTree": {"frame": {"loaderId": "new"}}},
        ]
    )
    browser.evaluate = AsyncMock(return_value=True)
    monkeypatch.setattr(service.asyncio, "sleep", AsyncMock())
    await browser.navigate("https://www.amazon.com/")
    assert browser.command.await_count == 3
    browser.evaluate.assert_awaited_once()


async def test_watch_direct_detail_without_search_and_keeps_missing(fake_browser):
    detail = {**card(), "rank_raw": "#12 in Sample", "reviews_raw": None}
    fake_browser.evaluate.return_value = {**page([]), "detail": detail}
    request = CollectionRequest(keyword="ASIN A000000001", target_asins=["A000000001"], max_products=1)
    result = await service.collect(request, fake_browser)
    assert result.status == "completed" and result.pages_collected == 0
    assert result.products[0].detail_status == "completed"
    assert result.products[0].review_count is None
    assert [c.args[0] for c in fake_browser.navigate.await_args_list] == [
        "https://www.amazon.com/dp/A000000001?language=en_US&currency=USD"]


async def test_watch_identity_mismatch_never_records_placeholder(fake_browser):
    fake_browser.evaluate.return_value = {**page([]), "detail": card("A000000002")}
    request = CollectionRequest(keyword="ASIN A000000001", target_asins=["A000000001"], max_products=1)
    result = await service.collect(request, fake_browser)
    assert result.status == "partial" and result.products == []
    assert result.issues[0].code == "detail_asin_mismatch"
