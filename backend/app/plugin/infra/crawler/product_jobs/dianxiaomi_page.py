"""通过店小秘浏览器页面执行采集、认领和回查。"""

import asyncio
import re
import logging
from time import monotonic
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

from app.plugin.module_product.dianxiaomi_workflow import (
    ClaimShop, ListingPreparation, PageOperationFailed, PageResultUnknown, process_claim_batch,
    process_pending_batch,
)

from ..auth_session import AuthSessionStore
from ..engine import BrowserJobOptions, browser_proxy_args, direct_browser_environment, run_browser_job
from ..login_service import DEVICE
from .ali1688 import CollectionFailure


ORIGIN = "https://www.dianxiaomi.com"
CAPTURE_PATH = "/web/productCrawl/dataAcquisition"
DRAFTS = {
    "aliexpress_full": ("速卖通全托管", "/web/smtChoice/draft"),
    "coupang": ("Coupang", "/web/coupangProduct/draft"),
}
DOMAINS = {"dianxiaomi.com", "www.dianxiaomi.com"}
CLAIM_DIALOG = "选择店铺-认领到采集箱"
SHOP_TAGS = ".shop-con .d-tag-group-item"
MAIN_ROWS = ".vxe-table--main-wrapper tr.vxe-body--row[rowid]:visible"
DRAFT_QUERIES = {"aliexpress_full": "/api/choiceProduct/pageList.json", "coupang": "/api/coupangProduct/pageList.json"}


def session_store(auth_dir):
    session = "default-dianxiaomi"
    return AuthSessionStore(
        Path(auth_dir) / "dianxiaomi" / (session + ".json"),
        scope=f"dianxiaomi:{session}:{DEVICE}", allowed_domains=DOMAINS,
    )


async def list_claim_shops(state, *, executable):
    from playwright.async_api import async_playwright

    async def read_page(context, path):
        page = await context.new_page()
        await page.goto(ORIGIN + path, wait_until="commit", timeout=8000)
        tags = page.locator(SHOP_TAGS).filter(visible=True)
        try:
            await tags.filter(has_text=re.compile(r"^\s*全部\s*$")).first.wait_for(timeout=14000)
        except Exception:
            DianxiaomiPages(page, {})._require_location(path)
            raise
        DianxiaomiPages(page, {})._require_location(path)
        names = [name.strip() for name in await tags.all_inner_texts()]
        return [name for name in names if name and name != "全部"]

    platforms = list(DRAFTS)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            executable_path=executable, headless=True, timeout=7000,
            args=["--no-sandbox", *browser_proxy_args("dianxiaomi")], env=direct_browser_environment(),
        )
        try:
            context = await browser.new_context(storage_state=state, locale="zh-CN")
            groups = await asyncio.gather(
                *(read_page(context, DRAFTS[platform][1]) for platform in platforms),
                return_exceptions=True,
            )
        finally:
            await browser.close()
    if all(isinstance(group, Exception) for group in groups):
        raise groups[0]
    return {
        "shops": [{"platform": platform, "name": name}
                  for platform, group in zip(platforms, groups) if isinstance(group, list)
                  for name in group],
        "unavailable_platforms": [platform for platform, group in zip(platforms, groups) if isinstance(group, Exception)],
    }


def _safe_hint(text):
    text = re.sub(r"https?://\S+|[A-Za-z0-9_+/=-]{16,}|\d{7,}", "[已隐藏]", text)
    return " ".join(text.split())[:120]


class TracedPages:
    """每个批次独享。写操作只提交一次，重试只针对只读查询。"""

    def __init__(self, pages, job_id, *, reuse_only=False):
        self.pages = pages
        self.job_id = job_id
        self.reuse_only = reuse_only
        self.submitted = set()
        self.saved = set()
        self.errors = {}

    async def _step(self, label, url, shop, action, *, readback=False):
        key = (url, shop)
        for attempt, delay in enumerate((0, 2, 5) if readback else (0,), 1):
            if delay:
                await asyncio.sleep(delay)
            start = monotonic()
            status = "异常"
            try:
                result = await action()
                if readback and not result:
                    raise PageResultUnknown("查询尚未找到匹配记录")
                status = "完成" if result is not None else "返回空值"
                self.errors.get(key, {}).pop(label, None)
                return result
            except (PageOperationFailed, PageResultUnknown) as exc:
                status = _safe_hint(str(exc)) or type(exc).__name__
                self.errors.setdefault(key, {})[label] = status
                if not readback or attempt == 3 or isinstance(exc, PageOperationFailed):
                    raise
            except Exception as exc:
                status = type(exc).__name__
                raise
            finally:
                logging.getLogger(__name__).warning(
                    "dx job=%s offer=%s platform=%s step=%s attempt=%d elapsed_ms=%d result=%s",
                    self.job_id, urlsplit(url).path.split("/")[-1], shop.platform if shop else "-",
                    label, attempt, (monotonic() - start) * 1000, status,
                )

    async def find_capture(self, url):
        return await self._step("通用采集箱查询", url, None, lambda: self.pages.find_capture(url),
                                readback=self.reuse_only)

    async def capture(self, url):
        if self.reuse_only:
            raise PageResultUnknown("仅复用原采集记录")
        try:
            await self._step("提交采集", url, None, lambda: self.pages.capture(url))
        except PageResultUnknown:
            pass  # 提交结果未知也只能读，绝不重发。
        return await self._step("采集后回查", url, None, lambda: self.pages.find_capture(url), readback=True)

    async def claim(self, url, shop):
        self.submitted.add((url, shop))
        return await self._step("认领提交", url, shop, lambda: self.pages.claim(url, shop))

    async def find_claim(self, url, shop):
        after = (url, shop) in self.submitted
        return await self._step("认领后回查" if after else "目标采集箱查询", url, shop,
                                lambda: self.pages.find_claim(url, shop), readback=after)

    async def find_pending(self, url, shop):
        label = "保存后回查" if (url, shop) in self.saved else "待发布查询"
        return await self._step(label, url, shop, lambda: self.pages.find_pending(url, shop))

    async def save_pending(self, url, shop, listing):
        self.saved.add((url, shop))
        return await self._step("填写并保存", url, shop, lambda: self.pages.save_pending(url, shop, listing))

    async def save_existing_claim(self, url, shop, listing, record):
        self.saved.add((url, shop))
        return await self._step("补写采集箱", url, shop,
                                lambda: self.pages.save_existing_claim(url, shop, listing, record))

    async def save_existing_pending(self, url, shop, listing, record):
        self.saved.add((url, shop))
        return await self._step("补写待发布", url, shop,
                                lambda: self.pages.save_existing_pending(url, shop, listing, record))

    def output(self, row):
        item = asdict(row)
        key = (row.source_url, row.shop)
        if row.state in ("failed", "check_required"):
            error = self.errors.get(key) or self.errors.get((row.source_url, None))
            if error or not row.issues:
                details = error or {"记录核对": "未确认唯一匹配的店小秘记录"}
                item["issues"] = (*row.issues, *({"field": k, "message": v} for k, v in details.items()))
        return item


async def watch_notices(page):
    # Match announcement controls, never accept a save or publish confirmation.
    close = page.locator(
        ".notice-list-modal__header-close:visible,"
        ".notice-list-modal .ant-modal-close:visible,"
        ".ant-notification-notice-close:visible,.el-notification__closeBtn:visible,"
        ".ant-tour-close:visible,.el-tour__closebtn:visible,"
        ".ant-modal-wrap:has(.notice-content__title) .ant-modal-close:visible,"
        ".el-dialog:has(.notice-content__title) .el-dialog__headerbtn .el-dialog__close:visible"
    ).last
    await page.add_locator_handler(close, lambda: close.click(timeout=3000))


class DianxiaomiPages:
    def __init__(self, page, draft_names):
        self.page = page
        self.draft_names = draft_names

    async def _go(self, path):
        await self.page.goto(ORIGIN + path, wait_until="domcontentloaded")
        self._require_location(path)

    def _require_location(self, path):
        address = urlsplit(self.page.url)
        if address.scheme != "https" or address.hostname not in DOMAINS or address.path != path:
            raise CollectionFailure("needs_login", "login_required")

    async def _close_guide(self):
        guide = self.page.locator(".guide-overlay:visible")
        skip = guide.get_by_text("跳过", exact=True)
        dismiss = guide.get_by_text("暂不考虑", exact=True)
        try:
            await skip.or_(dismiss).first.wait_for(timeout=2500)
        except Exception:
            if not await guide.count():
                return
            raise
        if await skip.count():
            await skip.click()
        try:
            await dismiss.click(timeout=1800)
        except Exception:
            if await guide.count():
                raise
        await guide.wait_for(state="hidden")

    async def _after_query(self, path, action):
        async with self.page.expect_request(
            lambda req: req.method == "POST" and urlsplit(req.url).hostname in DOMAINS and urlsplit(req.url).path == path
        ) as event:
            await action()
        request = await event.value
        response = await request.response()
        if response is None or not response.ok:
            raise PageResultUnknown("店小秘未完成筛选查询")
        await response.body()

    def _source_rows(self, source_url):
        source_path = urlsplit(source_url).path
        return self.page.locator(MAIN_ROWS).filter(
            has=self.page.locator(f'a[href*="{source_path}"]')
        )

    async def _capture_page(self):
        await self._go(CAPTURE_PATH)
        await self.page.get_by_role("button", name="开始采集", exact=True).wait_for()
        await self._close_guide()

    async def _find_capture_row(self, source_url, *, open_page=True):
        if open_page:
            await self._capture_page()
        mode = self.page.get_by_text("来源URL", exact=True)
        if "active" not in (await mode.get_attribute("class") or "").split():
            await mode.click()
        if "active" not in (await mode.get_attribute("class") or "").split():
            raise PageResultUnknown("来源 URL 筛选未生效")
        await self.page.locator("#c-searchValue").fill(source_url)
        await self._after_query("/api/crawl/list.json", self.page.get_by_role("button", name="搜索", exact=True).click)
        for label in ("未认领", "已认领"):
            tab = self.page.get_by_role("tab", name=re.compile(f"^{label}\\("))
            if await tab.get_attribute("aria-selected") != "true":
                await self._after_query("/api/crawl/list.json", tab.click)
            rows = self._source_rows(source_url)
            empty = self.page.locator(".vxe-grid--table-wrapper > .vxe-table.is--empty:visible")
            await rows.first.or_(empty.first).first.wait_for()
            count = await rows.count()
            if count == 1:
                return rows
            if count > 1:
                raise PageResultUnknown("通用采集箱存在多个相同来源")
        return None

    async def find_capture(self, source_url):
        try:
            return source_url if await self._find_capture_row(source_url) is not None else None
        except (CollectionFailure, PageResultUnknown):
            raise
        except Exception as error:
            raise PageResultUnknown("通用采集箱查询未确认") from error

    async def capture(self, source_url):
        try:
            await self._capture_page()
            auto = self.page.get_by_role("checkbox", name="自动认领", exact=True)
            if await auto.is_checked():
                await auto.uncheck()
            consent = self.page.get_by_role("checkbox", name=re.compile("采集请遵守平台相关规范"))
            if not await consent.is_checked():
                raise PageOperationFailed("请在店小秘网页确认采集协议")
            await self.page.get_by_placeholder(re.compile("请填写产品详情页的链接地址")).fill(source_url)
        except (CollectionFailure, PageOperationFailed):
            raise
        except Exception as error:
            raise PageOperationFailed("采集尚未提交") from error
        try:
            await self.page.get_by_role("button", name="开始采集", exact=True).click()
            progress = self.page.get_by_role("dialog", name="自动采集")
            await progress.get_by_text(re.compile("状态[：:]采集完成")).wait_for(timeout=90000)
            await progress.get_by_role("button", name="关闭", exact=True).click()
        except CollectionFailure:
            raise
        except Exception as error:
            raise PageResultUnknown("采集提交未确认 " + await self._notice()) from error

    async def claim(self, source_url, shop):
        try:
            dialog = await self._prepare_claim(source_url, shop)
        except (CollectionFailure, PageOperationFailed, PageResultUnknown):
            raise
        except Exception as error:
            raise PageOperationFailed("认领目标店铺未能确认") from error
        try:
            await dialog.get_by_role("button", name="确定", exact=True).click()
            await dialog.wait_for(state="hidden")
        except Exception as error:
            raise PageResultUnknown("认领未确认：" + await self._notice()) from error
        notice = await self._notice()
        if notice:
            logging.getLogger(__name__).warning("店小秘认领提示 %s", notice)

    async def _notice(self):
        try:
            return _safe_hint(" ".join(await self.page.locator(
                ".el-message:visible,.ant-message-notice:visible,.el-notification:visible,[role=alert]:visible"
            ).all_inner_texts()))
        except Exception:
            return ""

    async def _prepare_claim(self, source_url, shop):
        row = await self._find_capture_row(source_url)
        if row is None:
            raise PageOperationFailed("通用采集箱未找到来源商品")
        row_id = await row.get_attribute("rowid")
        if not row_id or not re.fullmatch(r"[A-Za-z0-9_-]+", row_id):
            raise PageOperationFailed("通用采集箱行标识无法确认")
        action = self.page.locator(f'tr[rowid="{row_id}"]').get_by_text("认领", exact=True).filter(visible=True)
        await action.click()
        dialog = self.page.get_by_role("dialog", name=CLAIM_DIALOG)
        label, _ = DRAFTS[shop.platform]
        await dialog.locator(".platform-btn").filter(has_text=re.compile(rf"^\s*{re.escape(label)}\s*$")).click()
        target = dialog.get_by_text(shop.shop_id, exact=True).filter(visible=True)
        await target.first.wait_for()
        if await target.count() != 1:
            raise PageOperationFailed("目标平台下店铺名称不唯一")
        await target.click()
        dedup = dialog.get_by_role("checkbox", name="已认领至相同店铺的产品不再认领")
        await dedup.check()
        await dialog.get_by_text(re.compile(r"已选\s*\(1\)")).wait_for()
        return dialog

    async def find_claim(self, source_url, shop):
        try:
            return await self._find_claim(source_url, shop)
        except (CollectionFailure, PageResultUnknown):
            raise
        except Exception as error:
            raise PageResultUnknown("目标采集箱未能核对") from error

    async def _find_claim(self, source_url, shop, path=None):
        path = path or DRAFTS[shop.platform][1]
        await self._go(path)
        draft_name = self.draft_names[shop]
        target = self.page.locator(SHOP_TAGS).filter(
            has_text=re.compile(rf"^\s*{re.escape(draft_name)}\s*$"), visible=True
        )
        await target.first.wait_for()
        if await target.count() != 1:
            raise PageResultUnknown("采集箱无法唯一定位目标店铺")
        await self._after_query(DRAFT_QUERIES[shop.platform], target.click)
        await self.page.get_by_role("button", name="搜索", exact=True).wait_for()
        # 目标采集箱没有来源 URL 搜索项，通过按店铺筛选的商品行核对来源。
        if not await target.evaluate("e => !!e.closest('.d-tag-group-item.active')"):
            raise PageResultUnknown("采集箱店铺筛选未确认")
        grid = self.page.locator(".d-grid-pager--wrapper .vxe-grid--table-wrapper").first
        shop_badge = self.page.get_by_text(f"「{draft_name}」", exact=True)
        rows = grid.locator(MAIN_ROWS).filter(has=shop_badge)
        empty = grid.locator(":scope > .vxe-table.is--empty:visible")
        await rows.first.or_(empty.first).first.wait_for()
        for number in range(1, 21):
            matches = self._source_rows(source_url).and_(rows)
            count = await matches.count()
            if count == 1:
                record_id = await matches.get_attribute("rowid")
                if record_id:
                    return record_id
            if count:
                raise PageResultUnknown("采集箱匹配结果不唯一")
            if not await rows.count():
                return None
            total = self.page.locator(".vxe-pager--total:visible").first
            if not await total.count():
                raise PageResultUnknown("采集箱分页总数未知")
            last = re.search(r"第\s*\d+\s*-\s*(\d+)\s*条", await total.locator("..").inner_text())
            count_text = re.search(r"共\s*(\d+)\s*条记录", await total.inner_text())
            if not last or not count_text:
                raise PageResultUnknown("采集箱分页范围未知")
            if int(last[1]) >= int(count_text[1]):
                return None
            jump = self.page.get_by_placeholder("页数", exact=True).filter(visible=True)
            if not await jump.count():
                raise PageResultUnknown("采集箱翻页入口无法确认")
            await jump.first.fill(str(number + 1))
            await self._after_query(DRAFT_QUERIES[shop.platform], lambda: jump.first.press("Enter"))
        raise PageResultUnknown("采集箱超过本次回查页数上限")


async def collect_and_claim(request, _job_id, *, auth_dir, executable, reuse_only=False):
    state = session_store(auth_dir).load(discard_expired=False)
    if not state:
        raise CollectionFailure("needs_login", "session_missing")

    async def run(context):
        page = context.page
        await watch_notices(page)
        page.set_default_timeout(12000)
        draft_names = {ClaimShop(target["platform"], target["name"]): target["draft_name"] for target in request["shops"]}
        if request.get("listings") is not None:
            from .aliexpress_pending import AliexpressPendingPages

            listings = {url: ListingPreparation.model_validate(request["listings"][url]) for url in request["source_urls"]}
            refresh = {
                (next(iter(listings)), next(iter(draft_names))): request["refresh_record_id"]
            } if request.get("refresh_record_id") else None
            adapter = AliexpressPendingPages(page, draft_names)
            pages = TracedPages(adapter, _job_id, reuse_only=reuse_only)
            results = await process_pending_batch(
                pages, listings, list(draft_names), refresh_records=refresh,
            )
            return {"items": [
                {**pages.output(row), "category": adapter.categories.get((row.source_url, row.shop))}
                for row in results
            ]}
        else:
            pages = TracedPages(DianxiaomiPages(page, draft_names), _job_id, reuse_only=reuse_only)
        results = await process_claim_batch(pages, request["source_urls"], list(draft_names))
        return {"items": [pages.output(row) for row in results]}

    return await run_browser_job(ORIGIN + CAPTURE_PATH, run, options=BrowserJobOptions(
        executable=executable, storage_state=state, locale="zh-CN",
        launch_args=("--no-sandbox", *browser_proxy_args("dianxiaomi")),
    ))
