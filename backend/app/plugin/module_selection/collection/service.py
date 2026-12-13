import asyncio
import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode

from app.plugin.infra.crawler.access_signals import AMAZON_ACCESS_SCRIPT
from app.plugin.infra.crawler.diagnostics import exception_facts

from .assistance import manual_status
from .browser import EdgeBrowser
from .diagnostics import capture_failure
from .runtime import CURRENT_ASSISTANCE, CURRENT_CHECKPOINT
from .schema import CollectionIssue, CollectionRequest, CollectionResult, MarketProduct, ObservationMetric

EXTRACT = Path(__file__).with_name("extract.js").read_text(encoding="utf-8").replace("__SHARED_AMAZON_ACCESS__", AMAZON_ACCESS_SCRIPT)


def normalize_product(data: dict, stage: str = "search") -> MarketProduct:
    raw_price = data.get("price_raw")
    price_match = re.fullmatch(r"(?:US\$|USD\s*|\$)\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{2})?)", raw_price or "")
    rating_match = re.search(r"\b([0-5](?:\.\d+)?)\s*(?:out of|颗星|星)", data.get("rating_raw") or "")
    review_text = data.get("reviews_raw") or ""
    review_match = re.search(r"\d[\d,]*", review_text) if "." not in review_text else None
    asin = data["asin"]
    product = MarketProduct(
        asin=asin,
        title=data["title"],
        url=f"https://www.amazon.com/dp/{asin}",
        image_url=data.get("image_url"),
        price_raw=raw_price,
        price=Decimal(price_match[1].replace(",", "")) if price_match else None,
        currency="USD" if price_match else None,
        rating=float(rating_match[1]) if rating_match else None,
        review_count=int(review_match[0].replace(",", "")) if review_match else None,
        recent_purchase_raw=data.get("recent_purchase_raw") or None,
        rank_raw=data.get("rank_raw") or None,
        variant_asins=sorted({value for value in data.get("variant_asins", []) if re.fullmatch(r"[A-Z0-9]{10}", value)}),
    )
    product.missing_fields = [field for field in ("image_url", "price", "rating", "review_count", "rank_raw", "recent_purchase_raw") if getattr(product, field) is None]
    product.raw_fields = {key: data.get(key) for key in ("price_raw", "rating_raw", "reviews_raw", "recent_purchase_raw", "rank_raw")}
    product.metrics = [ObservationMetric(kind=kind, raw=raw, source="amazon") for kind, raw in (
        ("purchase_hint", product.recent_purchase_raw), ("rank", product.rank_raw),
    ) if raw]
    product.quality_flags = ["missing_fields"] if product.missing_fields else []
    product.field_sources = {field: stage for field in (
        "image_url", "price", "rating", "review_count", "rank_raw", "recent_purchase_raw",
    ) if getattr(product, field) is not None}
    return product


class CollectionBlocked(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class DetailIdentityError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


async def snapshot(browser: EdgeBrowser) -> dict:
    navigation = getattr(browser, "navigation_info", {})
    status = navigation.get("http_status") if isinstance(navigation, dict) else None
    assistance = CURRENT_ASSISTANCE.get()
    if type(status) is int and status >= 400:
        error = CollectionBlocked(f"http_{status}", f"目标站返回 HTTP {status}，当前批次停止")
        error.retry_after_seconds = navigation.get("retry_after_seconds")
        if not manual_status(assistance, status, error.retry_after_seconds) or not await assistance(browser, error.code):
            raise error
    data = await browser.evaluate(EXTRACT)
    if not isinstance(data, dict):
        raise RuntimeError("页面没有返回可解析的内容")
    if data["blocked"]:
        needs_human = data["blocked"] in {"captcha", "human_verification"} or (
            data["blocked"] in {"access_denied", "age_verification", "login_required"}
            and hasattr(getattr(assistance, "client", None), "begin_verification")
        )
        if needs_human and assistance is not None:
            await capture_failure(browser, stage="manual_verification", code=data["blocked"], message="人工处理前的验证现场")
            if await assistance(browser, data["blocked"]):
                data = await browser.evaluate(EXTRACT)
                if isinstance(data, dict) and not data.get("blocked"):
                    return data
        message = "Amazon 要求人机验证，已暂停采集，等待人工处理" if data["blocked"] == "human_verification" else "页面要求人工验证或限制访问，采集已暂停"
        raise CollectionBlocked(data["blocked"], message)
    return data


async def verify_delivery(browser: EdgeBrowser, postal_code: str) -> str:
    try:
        return await _verify_delivery(browser, postal_code)
    except TimeoutError as error:
        assistance = CURRENT_ASSISTANCE.get()
        if assistance is not None:
            await capture_failure(browser, stage="manual_verification", code="delivery_unverified",
                                  message="配送控件超时，等待人工确认美国配送邮编", error=error)
            if await assistance(browser, "delivery_unverified", postal_code=postal_code):
                verified = await snapshot(browser)
                if postal_code in (verified.get("delivery") or ""):
                    return verified["delivery"]
        raise CollectionBlocked("delivery_unverified", "美国配送邮编确认超时，本批已停止；请检查配送设置后人工重试") from error


async def _verify_delivery(browser: EdgeBrowser, postal_code: str) -> str:
    data = await snapshot(browser)
    if postal_code in (data["delivery"] or ""):
        return data["delivery"]
    configure = getattr(type(browser), 'configure_delivery', None)
    if configure is not None:
        await configure(browser, postal_code)
        verified = await snapshot(browser)
        if postal_code in (verified['delivery'] or ''):
            return verified['delivery']
        raise CollectionBlocked('delivery_unverified', '操作后页面仍未确认美国配送地区')
    # 页面 DOM 已就绪时，异步加载的地区弹窗处理器仍可能尚未绑定。
    await asyncio.sleep(1)
    clicked = await browser.evaluate("""(() => {
      const button = document.querySelector('#nav-global-location-popover-link');
      if (!button) return false;
      button.click(); return true;
    })()""")
    if not clicked:
        raise CollectionBlocked("delivery_unverified", "找不到配送地区设置，未确认美国配送条件")
    async with asyncio.timeout(browser.timeout * 2):
        attempts = 0
        while not await browser.evaluate("!!document.querySelector('#GLUXZipUpdateInput')"):
            await snapshot(browser)
            await asyncio.sleep(1)
            attempts += 1
            if attempts == 3:
                await browser.evaluate("document.querySelector('#nav-global-location-popover-link')?.click()")
        applied = await browser.evaluate(
            """(() => {
          const input = document.querySelector('#GLUXZipUpdateInput');
          const apply = document.querySelector('#GLUXZipUpdate input, #GLUXZipUpdate button');
          if (!input || !apply) return false;
          input.value = POSTAL_CODE;
          input.dispatchEvent(new Event('input', { bubbles: true }));
          input.dispatchEvent(new Event('change', { bubbles: true }));
          apply.click(); return true;
        })()""".replace("POSTAL_CODE", json.dumps(postal_code))
        )
        if not applied:
            raise CollectionBlocked("delivery_unverified", "配送地区表单结构发生变化")
        while True:
            data = await snapshot(browser)
            if postal_code in (data["delivery"] or ""):
                return data["delivery"]
            confirmation = await browser.evaluate("document.querySelector('.a-popover-inner')?.innerText || ''")
            # 确认文案可能只显示城市及邮编；刷新后仍必须从配送栏再次验证。
            if postal_code in confirmation:
                await browser.navigate(await browser.evaluate("location.href"))
                verified = await snapshot(browser)
                if postal_code in (verified["delivery"] or ""):
                    return verified["delivery"]
                raise CollectionBlocked("delivery_unverified", "邮编提交后页面仍未确认美国配送地区")
            await asyncio.sleep(0.5)


def search_url(keyword: str, page: int) -> str:
    return "https://www.amazon.com/s?" + urlencode(
        {
            "k": keyword.strip(),
            "page": page,
            "language": "en_US",
            "currency": "USD",
        }
    )


def entry_url(request):
    return (f"https://www.amazon.com/dp/{request.target_asins[0]}?language=en_US&currency=USD"
            if request.target_asins else search_url(request.keyword, request.start_page))


async def collect(request: CollectionRequest, browser: EdgeBrowser) -> CollectionResult:
    checkpoint = CURRENT_CHECKPOINT.get()
    result = checkpoint.load(request) if checkpoint is not None else CollectionResult(request=request)
    stage = "market_context"
    current_asin, actual_asin = None, None
    delivery_repair_attempted = False

    async def read_in_market(page_url: str) -> dict:
        nonlocal delivery_repair_attempted
        data = await snapshot(browser)
        if request.postal_code in (data["delivery"] or ""):
            return data
        configure = getattr(type(browser), "configure_delivery", None)
        message = f"配送地区已变化，尚未确认邮编 {request.postal_code}，已暂停采集"
        if configure is not None and not delivery_repair_attempted:
            delivery_repair_attempted = True
            try:
                await configure(browser, request.postal_code)
                await browser.navigate(page_url)
                data = await snapshot(browser)
            except TimeoutError as error:
                raise CollectionBlocked("delivery_changed", message) from error
            if request.postal_code in (data["delivery"] or ""):
                return data
        raise CollectionBlocked("delivery_changed", message)

    try:
        await browser.navigate(entry_url(request))
        result.delivery_text = await verify_delivery(browser, request.postal_code)
        result.delivery_verified = True
        products = {product.asin: product for product in result.products}
        if request.target_asins and not products:
            result.products = [MarketProduct(asin=asin, title="", url=f"https://www.amazon.com/dp/{asin}")
                               for asin in request.target_asins]
            if checkpoint is not None:
                checkpoint.save(result, search_done=True)
        elif not request.target_asins and (checkpoint is None or not checkpoint.search_done):
            stage = "search"
            excluded = set(request.exclude_product_ids)
            start = checkpoint.next_page if checkpoint is not None else request.start_page
            stop = min(101, request.start_page + request.max_pages)
            for page in range(start, stop):
                await asyncio.sleep(request.interval_seconds)
                page_url = search_url(request.keyword, page)
                if page > request.start_page:
                    await browser.navigate(page_url)
                data = await read_in_market(page_url)
                if not data["cards"]:
                    raise CollectionBlocked("empty_results", "未取得商品卡片，无法判定空结果或访问异常")
                result.pages_collected += 1
                remaining_cards = False
                for index, card in enumerate(data["cards"]):
                    if card.get("asin") in excluded:
                        continue
                    if re.fullmatch(r"[A-Z0-9]{10}", card.get("asin", "")) and card.get("title"):
                        products.setdefault(card["asin"], normalize_product(card))
                        result.products = list(products.values())
                        if card.get("price_raw") and products[card["asin"]].currency != "USD":
                            raise CollectionBlocked("currency_unverified", "出现非美元或无法识别的报价，暂停采集")
                    if len(products) >= request.max_products:
                        remaining_cards = index < len(data["cards"]) - 1
                        break
                result.products = list(products.values())
                result.next_page = page if remaining_cards else page + 1
                result.search_exhausted = (not data["has_next"] and not remaining_cards) or result.next_page > 100
                finished = len(products) >= request.max_products or not data["has_next"] or page + 1 == stop
                if checkpoint is not None:
                    checkpoint.save(result, search_done=finished, next_page=page + 1)
                if finished:
                    break
            result.products = list(products.values())
        stage = "detail"
        for index, product in enumerate(result.products):
            if checkpoint is not None and product.detail_status == "completed":
                continue
            current_asin, actual_asin = product.asin, None
            await asyncio.sleep(request.interval_seconds)
            try:
                page_url = product.url + "?language=en_US&currency=USD"
                if not request.target_asins or index > 0:
                    await browser.navigate(page_url)
                # Amazon may render the title before the facts table. Re-read the same page
                # when only its identity is missing, with no additional network navigation.
                for attempt in range(4):
                    data = await read_in_market(page_url)
                    detail = data["detail"]
                    actual_asin = detail.get("asin")
                    if actual_asin or not detail["title"] or attempt == 3:
                        break
                    await asyncio.sleep(1)
                if not detail["title"]:
                    raise RuntimeError("未取得详情页主商品标题")
                if not actual_asin:
                    raise DetailIdentityError("detail_asin_missing", "未读取到详情页主商品 ASIN，保留列表记录")
                if actual_asin != product.asin:
                    raise DetailIdentityError("detail_asin_mismatch", "详情页主商品 ASIN 与请求不一致，保留列表记录")
                merged = product.model_dump()
                for key, value in detail.items():
                    if value is not None and value != []:
                        merged[key] = value
                # 详情页价格或评分缺失时，保留列表原始字段及来源阶段。
                if detail.get("price_raw") is None:
                    merged["price_raw"] = product.price_raw
                enriched = normalize_product(merged, stage="detail")
                if detail.get("price_raw") and enriched.currency != "USD":
                    raise CollectionBlocked("currency_unverified", "详情页出现非美元或无法识别的报价")
                for raw, field in (("rating_raw", "rating"), ("reviews_raw", "review_count")):
                    if not detail.get(raw):
                        setattr(enriched, field, getattr(product, field))
                        if getattr(enriched, field) is not None:
                            enriched.missing_fields = [name for name in enriched.missing_fields if name != field]
                enriched.detail_status = "completed"
                for raw in ("rating_raw", "reviews_raw"):
                    if not detail.get(raw):
                        enriched.raw_fields[raw] = product.raw_fields.get(raw)
                for raw, field in (("price_raw", "price"), ("rating_raw", "rating"), ("reviews_raw", "review_count"),
                                   ("image_url", "image_url"), ("rank_raw", "rank_raw"), ("recent_purchase_raw", "recent_purchase_raw")):
                    if not detail.get(raw) and field in product.field_sources:
                        enriched.field_sources[field] = product.field_sources[field]
                enriched.quality_flags = ["missing_fields"] if enriched.missing_fields else []
                result.products[index] = enriched
                if checkpoint is not None:
                    checkpoint.save(result, search_done=True)
            except CollectionBlocked:
                product.detail_status = "blocked"
                product.quality_flags = list(dict.fromkeys([*product.quality_flags, "detail_blocked"]))
                raise
            except (RuntimeError, TimeoutError) as error:
                product.detail_status = "failed"
                product.quality_flags = list(dict.fromkeys([*product.quality_flags, "detail_failed"]))
                code, message = getattr(error, "code", "detail_failed"), str(error) or "商品详情加载超时"
                browser_failure = exception_facts(error)['browser_failure']
                if browser_failure:
                    code = browser_failure
                reference = await capture_failure(browser, stage=stage, code=code, message=message,
                                                  expected_asin=current_asin, actual_asin=actual_asin, error=error)
                result.issues.append(CollectionIssue(stage=stage, asin=product.asin, code=code, message=message, diagnostic_ref=reference))
                if browser_failure:
                    break
        if request.target_asins:
            result.products = [p for p in result.products if p.detail_status == "completed"]
        result.status = "partial" if result.issues else "completed"
    except CollectionBlocked as error:
        if checkpoint is not None:
            checkpoint.record_blocked_page(browser)
        result.status = "partial" if result.products else "blocked"
        reference = await capture_failure(browser, stage=stage, code=error.code, message=str(error),
                                          expected_asin=current_asin, actual_asin=actual_asin, error=error)
        result.issues.append(CollectionIssue(stage=stage, code=error.code, message=str(error), asin=current_asin, diagnostic_ref=reference,
                                            retry_after_seconds=getattr(error, "retry_after_seconds", None)))
    except (RuntimeError, TimeoutError, OSError) as error:
        result.status = "partial" if result.products else "failed"
        message = str(error) or "页面操作超时，未确认市场条件或商品内容"
        reference = await capture_failure(browser, stage=stage, code="collection_failed", message=message,
                                          expected_asin=current_asin, actual_asin=actual_asin, error=error)
        result.issues.append(CollectionIssue(stage=stage, code="collection_failed", message=message, diagnostic_ref=reference))
    if request.target_asins:
        result.products = [p for p in result.products if p.detail_status == "completed"]
    result.finished_at = datetime.now(UTC)
    return result
