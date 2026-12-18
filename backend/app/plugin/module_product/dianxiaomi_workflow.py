"""店小秘第一阶段的批次规则，网页操作由 Collector 适配器提供。"""

from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, PositiveFloat

LISTING_BATCH_BYTES = 8 * 1024 * 1024

MATERIAL_ALIASES = {
    "硅胶": "Silicone", "不锈钢": "Stainless Steel", "金属": "Metal",
    "铝合金": "Aluminum Alloy", "塑料": "Plastic", "皮革": "Leather",
}


class ListingIssue(BaseModel):
    field: str = Field(min_length=1, max_length=100)
    sku: str | None = Field(default=None, max_length=64)
    message: str | None = Field(default=None, max_length=240)


class ListingPackage(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    weight_kg: PositiveFloat | None = None
    length_cm: PositiveFloat | None = None
    width_cm: PositiveFloat | None = None
    height_cm: PositiveFloat | None = None


class ListingVariant(BaseModel):
    omit_image: bool = False
    source_name: str | None = None
    sku_code: str = Field(min_length=1, max_length=50)
    name: str | None = Field(default=None, min_length=1, max_length=20, pattern=r"^[A-Za-z0-9 ().-]+$")
    supply_price_cny: PositiveFloat | None = None
    package: ListingPackage
    stock: int | None = Field(default=None, ge=1, le=999, strict=True)
    image: str | None = Field(default=None, max_length=2048, pattern=r"^https://")


class ListingImage(BaseModel):
    url: str = Field(max_length=2048, pattern=r"^https://")
    white_background: bool = False
    black_background: bool = False
    translated_jpeg: str | None = Field(default=None, max_length=2_666_668, pattern=r"^[A-Za-z0-9+/]+={0,2}$")
    previous_image_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    fallback: bool = False


class PlatformCategory(BaseModel):
    path: str = Field(min_length=1, max_length=512)
    leaf_id: str = Field(default="", max_length=64)


class PendingListing(BaseModel):
    unavailable_urls: list[str] = Field(default_factory=list, max_length=116)
    category_mapping: PlatformCategory | None = None
    merchant_code: str | None = None
    gallery_urls: list[str] = Field(default_factory=list)
    detail_urls: list[str] = Field(default_factory=list)
    power_supply: str | None = Field(default=None, min_length=1, max_length=50)
    title: str | None = Field(default=None, min_length=1, max_length=124, pattern=r"^[ -~]+$")
    description: str | None = Field(default=None, min_length=1, max_length=8000)
    material: str | None = Field(default=None, max_length=100)
    material_hint: str | None = Field(default=None, max_length=100)
    shipping_origin: str | None = Field(default=None, min_length=1, max_length=100)
    variants: list[ListingVariant] = Field(max_length=100)
    images: list[ListingImage] = Field(max_length=16)
    sku_images: list[ListingImage] = Field(default_factory=list, max_length=100)
    localized_images: bool = False
    gallery_translation_failed: bool = False


class ListingPreparation(BaseModel):
    listing: PendingListing | None = None
    issues: list[ListingIssue] = Field(default_factory=list, max_length=600)


@dataclass(frozen=True)
class ClaimShop:
    platform: Literal["aliexpress_full", "coupang"]
    shop_id: str


@dataclass(frozen=True)
class ClaimResult:
    source_url: str
    shop: ClaimShop
    state: Literal["existing", "claimed", "failed", "check_required", "pending", "pending_existing", "online_existing", "missing_fields"]
    record_id: str | None = None
    issues: tuple[dict, ...] = ()


class PageOperationFailed(Exception):
    """页面明确拒绝操作，或明确未提交请求。"""


class PageResultUnknown(Exception):
    """页面未能确认操作结果，须回查后才能继续。"""

    def __init__(self, message="", *, issues=()):
        super().__init__(message)
        self.issues = issues

class ListingIncomplete(PageOperationFailed):
    def __init__(self, *issues: ListingIssue):
        self.issues = issues
        super().__init__("刊登资料缺失")


class ClaimPages(Protocol):
    async def find_claim(self, source_url: str, shop: ClaimShop) -> str | None: ...

    async def find_capture(self, source_url: str) -> str | None: ...

    async def capture(self, source_url: str) -> str: ...

    async def claim(self, capture_id: str, shop: ClaimShop) -> None: ...


async def _claim_one(
    pages: ClaimPages, source_url: str, capture_id: str, shop: ClaimShop
) -> ClaimResult:
    try:
        await pages.claim(capture_id, shop)
    except PageOperationFailed:
        return ClaimResult(source_url, shop, "failed")
    except PageResultUnknown:
        pass

    try:
        record_id = await pages.find_claim(source_url, shop)
    except (PageOperationFailed, PageResultUnknown):
        record_id = None

    if record_id:
        return ClaimResult(source_url, shop, "claimed", record_id)
    return ClaimResult(source_url, shop, "check_required")


async def process_claim_batch(
    pages: ClaimPages, source_urls: list[str], shops: list[ClaimShop]
) -> list[ClaimResult]:
    """处理一个已启动的批次。开关由调度器在批次之间检查。"""
    results = []
    target_shops = list(dict.fromkeys(shops))
    for source_url in dict.fromkeys(source_urls):
        pending = []
        for shop in target_shops:
            try:
                existing = await pages.find_claim(source_url, shop)
            except (PageOperationFailed, PageResultUnknown):
                results.append(ClaimResult(source_url, shop, "check_required"))
                continue
            if existing:
                results.append(ClaimResult(source_url, shop, "existing", existing))
            else:
                pending.append(shop)

        if not pending:
            continue
        try:
            capture_id = await pages.find_capture(source_url) or await pages.capture(source_url)
        except PageOperationFailed:
            results.extend(ClaimResult(source_url, shop, "failed") for shop in pending)
            continue
        except PageResultUnknown:
            results.extend(ClaimResult(source_url, shop, "check_required") for shop in pending)
            continue

        for shop in pending:
            results.append(await _claim_one(pages, source_url, capture_id, shop))
    return results


class ListingPages(ClaimPages, Protocol):
    async def find_pending(self, source_url: str, shop: ClaimShop) -> str | None: ...

    async def save_pending(self, source_url: str, shop: ClaimShop, listing: PendingListing) -> tuple[dict, ...] | None: ...

    async def save_existing_pending(
        self, source_url: str, shop: ClaimShop, listing: PendingListing, record_id: str
    ) -> tuple[dict, ...] | None: ...

    async def save_existing_claim(
        self, source_url: str, shop: ClaimShop, listing: PendingListing, record_id: str
    ) -> tuple[dict, ...] | None: ...


async def process_pending_batch(
    pages: ListingPages, listings: dict[str, ListingPreparation], shops: list[ClaimShop],
    *, refresh_records: dict[tuple[str, ClaimShop], str] | None = None,
) -> list[ClaimResult]:
    results = []
    for source_url, prepared in listings.items():
        awaiting_claim = []
        for shop in shops:
            try:
                existing = await pages.find_pending(source_url, shop)
            except (PageOperationFailed, PageResultUnknown):
                results.append(ClaimResult(source_url, shop, "check_required"))
                continue
            expected = (refresh_records or {}).get((source_url, shop))
            if expected is not None:
                try:
                    collected = await pages.find_claim(source_url, shop) if existing is None else None
                except (PageOperationFailed, PageResultUnknown):
                    results.append(ClaimResult(source_url, shop, "check_required", expected))
                    continue
                if (existing or collected) != expected:
                    results.append(ClaimResult(source_url, shop, "check_required", existing))
                elif prepared.listing is None:
                    issues = prepared.issues or [ListingIssue(field="刊登资料")]
                    results.append(ClaimResult(source_url, shop, "missing_fields", existing,
                                               tuple(issue.model_dump() for issue in issues)))
                else:
                    claim = ClaimResult(source_url, shop, "pending_existing" if existing else "existing", expected)
                    results.append(await _save_and_verify(pages, claim, prepared.listing, prepared.issues, reuse=True))
            elif existing:
                results.append(ClaimResult(source_url, shop, "pending_existing", existing))
            else:
                awaiting_claim.append(shop)

        for claim in await process_claim_batch(pages, [source_url], awaiting_claim):
            if not claim.record_id:
                results.append(claim)
            elif prepared.listing is None:
                issues = prepared.issues or [ListingIssue(field="刊登资料")]
                results.append(ClaimResult(source_url, claim.shop, "missing_fields", claim.record_id,
                                           tuple(issue.model_dump() for issue in issues)))
            else:
                results.append(await _save_and_verify(pages, claim, prepared.listing, prepared.issues))
    return results


async def _save_and_verify(pages: ListingPages, claim: ClaimResult, listing: PendingListing, issues=(), *, reuse=False) -> ClaimResult:
    source_url, shop = claim.source_url, claim.shop
    preparation = tuple(issue.model_dump() for issue in issues)
    preparation += tuple(ListingIssue(field="1688 库存", sku=row.sku_code, message="未取得可售库存").model_dump()
                         for row in listing.variants if row.stock is None)
    try:
        filling_issues = ()
        if claim.state == "pending_existing":
            filling_issues = await pages.save_existing_pending(source_url, shop, listing, claim.record_id) or ()
        elif reuse:
            filling_issues = await pages.save_existing_claim(source_url, shop, listing, claim.record_id) or ()
        else:
            filling_issues = await pages.save_pending(source_url, shop, listing) or ()
    except ListingIncomplete as exc:
        return ClaimResult(source_url, shop, "missing_fields", claim.record_id,
                           (*preparation, *(issue.model_dump() for issue in exc.issues)))
    except PageOperationFailed:
        return ClaimResult(source_url, shop, "failed", claim.record_id, preparation)
    except PageResultUnknown as exc:
        filling_issues = exc.issues
    try:
        pending = await pages.find_pending(source_url, shop)
    except ListingIncomplete as exc:
        return ClaimResult(source_url, shop, "check_required", claim.record_id,
                           (*preparation, *filling_issues, *(issue.model_dump() for issue in exc.issues)))
    except (PageOperationFailed, PageResultUnknown):
        pending = None
    if claim.state == "pending_existing" and pending != claim.record_id:
        return ClaimResult(source_url, shop, "check_required", claim.record_id, (*preparation, *filling_issues))
    return ClaimResult(source_url, shop, "pending" if pending else "check_required", pending or claim.record_id,
                       (*preparation, *filling_issues))
