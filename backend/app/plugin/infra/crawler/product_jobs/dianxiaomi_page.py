"""通过店小秘浏览器页面执行采集、认领和回查。"""

import asyncio
import re
import logging
import os
from time import monotonic, monotonic_ns
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from app.plugin.module_product.dianxiaomi_workflow import (
    ClaimShop, ListingIncomplete, ListingPreparation, PageOperationFailed, PageResultUnknown, process_claim_batch,
    process_pending_batch,
)

from ..auth_session import AuthSessionStore
from ..engine import BrowserJobOptions, browser_proxy_args, direct_browser_environment, run_browser_job
from ..login_service import DEVICE
from .ali1688 import CollectionFailure
from .dianxiaomi_batch import process_grouped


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


FILTER_SECONDS = 15
READBACK_SECONDS = 60
WRITE_STEPS = {"填写并保存", "补写采集箱", "补写待发布"}


class FailureScreenshots:
    """Persist paired screenshots only for failed development operations."""

    def __init__(self, job_id):
        root = os.getenv("COLLECTOR_DIANXIAOMI_ERROR_SCREENSHOTS_DIR", "").strip()
        name = job_id[:8] if re.fullmatch(r"[0-9a-f]{32}", job_id or "") else job_id
        self.directory = Path(root) / name if root and re.fullmatch(r"[A-Za-z0-9_-]+", name or "") else None

    async def before(self, page, *, target=None):
        if self.directory is None or page is None:
            return None
        try:
            if target is not None and await target.count() == 1:
                return await target.screenshot(type="jpeg", quality=80, timeout=3000)
            return await page.screenshot(type="jpeg", quality=80, timeout=2000, mask=[
                page.locator("header, input, textarea, .shop-con, .d-tag-group-item"),
            ])
        except Exception as exc:
            logging.getLogger(__name__).warning("店小秘操作前截图失败（%s）", type(exc).__name__)
            return None

    async def failed(self, page, label, before, *, target=None):
        if self.directory is None:
            return
        safe_label = re.sub(r"[^\w-]+", "-", label).strip("-")[:50]
        stem = f"{monotonic_ns()}-{safe_label}"
        after = await self.before(page, target=target)
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            for phase, data in (("before", before), ("error", after)):
                if data:
                    file = self.directory / f"{stem}-{phase}.jpg"
                    with open(file, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
                        output.write(data)
        except OSError as exc:
            logging.getLogger(__name__).warning("店小秘诊断截图写入失败（%s）", type(exc).__name__)


class TracedPages:
    """每个批次独享。写操作只提交一次，重试只针对只读查询。"""

    def __init__(self, pages, job_id, *, reuse_only=False):
        self.pages = pages
        self.job_id = job_id
        self.reuse_only = reuse_only
        self.submitted = set()
        self.saved = set()
        self.errors = {}
        self.report = lambda message: None
        self.position = ""
        self.unverified = set()
        self.screenshots = FailureScreenshots(job_id)

    def _budget(self, label, key):
        return 360 if label in WRITE_STEPS else READBACK_SECONDS

    async def _step(self, label, url, shop, action, *, readback=False):
        self.report(f"{label}中 {self.position}")
        key = (url, shop)
        for attempt, delay in enumerate((0, 2, 5) if readback else (0,), 1):
            if delay:
                await asyncio.sleep(delay)
            page = getattr(self.pages, "page", None)
            before = await self.screenshots.before(page)
            start = monotonic()
            status = "异常"
            try:
                budget = self._budget(label, key)
                try:
                    if budget is not None and budget <= 0:
                        raise TimeoutError
                    async with asyncio.timeout(budget):
                        result = await action()
                except TimeoutError as exc:
                    if label in WRITE_STEPS and key not in getattr(self.pages, "pending_fields", {}):
                        self.unverified.add(key)
                    elapsed = monotonic() - start
                    stage = getattr(self.pages, "editor_stage", "") if label in WRITE_STEPS else ""
                    detail = f"，最后执行步骤为{stage}" if isinstance(stage, str) and stage else ""
                    raise PageResultUnknown(f"{label}超时（{elapsed:.1f} 秒）{detail}，需核对原记录") from exc
                if readback and not result:
                    raise PageResultUnknown("查询尚未找到匹配记录")
                status = "完成" if result is not None else "返回空值"
                self.errors.get(key, {}).pop(label, None)
                return result
            except (PageOperationFailed, PageResultUnknown) as exc:
                await self.screenshots.failed(page, f"{label}-{attempt}", before)
                if label in WRITE_STEPS and key not in getattr(self.pages, "pending_fields", {}):
                    self.unverified.add(key)
                status = _safe_hint(str(exc)) or type(exc).__name__
                if not isinstance(exc, ListingIncomplete) or not exc.issues:
                    self.errors.setdefault(key, {})[label] = status
                if not readback or attempt == 3 or isinstance(exc, PageOperationFailed):
                    raise
            except Exception as exc:
                await self.screenshots.failed(page, f"{label}-{attempt}", before)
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
        if (url, shop) in self.unverified:
            # An old draft still present in the list cannot prove a timed-out edit was saved.
            raise PageResultUnknown("未完成填写，不能仅凭列表确认保存")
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
        if row.state == "pending" and isinstance(confirmed := getattr(self.pages, "confirmed_skus", None), dict):
            item["issues"] = tuple(issue for issue in row.issues if not (
                issue.get("field") == "规格图" and issue.get("sku") in confirmed.get(key, ())
            ))
        if row.state in ("failed", "check_required"):
            error = self.errors.get(key) or self.errors.get((row.source_url, None))
            if error or not row.issues:
                details = error or {"记录核对": "未确认唯一匹配的店小秘记录"}
                item["issues"] = (*row.issues, *({"field": k, "message": v} for k, v in details.items()))
        return item


NOTICE_CLOSE = (
    ".notice-list-modal__header-close:visible,"
    ".notice-list-modal .ant-modal-close:visible,"
    ".ant-notification-notice-close:visible,.el-notification__closeBtn:visible,"
    ".ant-tour-close:visible,.el-tour__closebtn:visible,"
    ".ant-modal-wrap:has(.notice-content__title) .ant-modal-close:visible,"
    ".el-dialog:has(.notice-content__title) .el-dialog__headerbtn .el-dialog__close:visible"
)


async def dismiss_overlays(page):
    from playwright.async_api import Error as BrowserError

    # Re-resolve both layers after each click. A notice can cover the guide or vice versa.
    guide = page.locator(".guide-overlay:visible:has(.guide-btn)")
    controls = (
        ("公告或导览", page.locator(NOTICE_CLOSE).last),
        ("引导·暂不考虑", guide.get_by_text("暂不考虑", exact=True).filter(visible=True).last),
        ("引导·跳过", guide.get_by_text("跳过", exact=True).filter(visible=True).last),
    )
    for attempt in range(3):
        for name, button in controls:
            if not await button.count():
                continue
            try:
                if name.startswith("引导·") and attempt:
                    # The inline guide can overlap its own target during the transition.
                    await button.dispatch_event("click", timeout=1000)
                else:
                    await button.click(timeout=1500)
            except BrowserError as exc:
                if page.is_closed():
                    raise
                logging.getLogger(__name__).warning("dx overlay=%s attempt=%d error=%s",
                                                    name, attempt + 1, type(exc).__name__)
        await asyncio.sleep(0.65 * (attempt + 1))
        if not await guide.count() and not await controls[0][1].count():
            return
    remaining = "新手引导" if await guide.count() else "公告或导览"
    logging.getLogger(__name__).warning("dx overlay=%s 重试关闭后仍遮挡页面", remaining)


async def watch_notices(page):
    # One handler for stacked overlays, including those that arrive after navigation.
    trigger = page.locator(".guide-overlay:visible:has(.guide-btn)," + NOTICE_CLOSE).last
    await page.add_locator_handler(trigger, lambda: dismiss_overlays(page))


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

    async def _after_query(self, path, action):
        from playwright.async_api import TimeoutError as BrowserTimeout

        stage = "触发筛选"
        try:
            # Playwright's default action timeout does not bound response() or body().
            async with asyncio.timeout(FILTER_SECONDS):
                async with self.page.expect_request(
                    lambda req: req.method == "POST" and urlsplit(req.url).hostname in DOMAINS
                    and urlsplit(req.url).path == path
                ) as event:
                    await action()
                    stage = "等待筛选请求"
                request = await event.value
                stage = "等待筛选响应头"
                response = await request.response()
                if response is None:
                    raise PageResultUnknown("店小秘筛选请求未收到响应")
                if not response.ok:
                    raise PageResultUnknown(f"店小秘筛选请求返回 HTTP {response.status}")
                stage = "读取筛选响应正文"
                await response.body()
        except (TimeoutError, BrowserTimeout) as exc:
            raise PageResultUnknown(f"店小秘{stage}超时") from exc

    def _source_rows(self, source_url):
        source_path = urlsplit(source_url).path
        return self.page.locator(MAIN_ROWS).filter(
            has=self.page.locator(f'a[href*="{source_path}"]')
        )

    def _on_capture_page(self):
        address = urlsplit(self.page.url)
        if (address.scheme != "https" or address.hostname not in DOMAINS
                or re.search(r"login|signin", address.path, re.I)):
            raise CollectionFailure("needs_login", "login_required")
        return address.path == CAPTURE_PATH

    def _capture_location_error(self):
        path = _safe_hint(urlsplit(self.page.url).path) or "/"
        return PageOperationFailed(f"店小秘离开链接采集页，当前路径 {path}，未提交")

    async def _capture_page(self):
        box = self.page.get_by_placeholder(re.compile("请填写产品详情页的链接地址"))
        for _ in range(2):
            await self.page.goto(ORIGIN + CAPTURE_PATH, wait_until="domcontentloaded", timeout=25000)
            try:
                async with asyncio.timeout(25):
                    while self._on_capture_page() and not await box.is_visible():
                        await asyncio.sleep(.25)
            except TimeoutError as exc:
                if self._on_capture_page():
                    raise PageOperationFailed("链接采集页打开后 25 秒内未显示采集输入框，未提交") from exc
            if not self._on_capture_page():
                continue
            try:
                await self.page.locator("#dPageLoading:visible").wait_for(state="hidden", timeout=35000)
                if not self._on_capture_page():
                    continue
                await box.click(trial=True)
            except Exception as exc:
                if not self._on_capture_page():
                    continue
                if await self.page.locator("#dPageLoading:visible").count():
                    raise PageOperationFailed("店小秘链接采集页加载遮罩未消失，未提交") from exc
                if await self.page.locator(".guide-overlay:visible," + NOTICE_CLOSE).count():
                    raise PageOperationFailed("引导或公告未关闭，采集输入框仍被遮挡") from exc
                raise
            if self._on_capture_page():
                return
        raise self._capture_location_error()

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
        await self.capture_many([source_url], ())

    async def capture_many(self, links, targets):
        try:
            stage = "打开链接采集页并检查引导"
            await self._capture_page()
            stage = "检查自动认领与采集协议"
            auto = self.page.get_by_role("checkbox", name="自动认领", exact=True)
            if not targets and await auto.is_checked():
                await auto.uncheck()
            consent = self.page.get_by_role("checkbox", name=re.compile("采集请遵守平台相关规范"))
            if not await consent.is_checked():
                raise PageOperationFailed("请在店小秘网页确认采集协议")
            box = self.page.get_by_placeholder(re.compile("请填写产品详情页的链接地址"))
            text = "\n".join(links)
            stage = "填写采集链接"
            if not self._on_capture_page():
                raise self._capture_location_error()
            await box.fill(text)
            if targets:
                stage = "打开自动认领设置"
                await self._open_auto_claim_settings(auto)
                dialog = await self._select_targets(targets)
                await self._shop_step("点击认领设置的确定按钮",
                                      lambda: dialog.get_by_role("button", name="确定", exact=True).click(),
                                      retry=False)
                await self._shop_step("确认后等待认领设置弹窗关闭",
                                      lambda: dialog.wait_for(state="hidden", timeout=10000))
            stage = "核对自动认领开关与链接"
            if await auto.is_checked() != bool(targets) or (await box.input_value()).strip() != text:
                raise PageOperationFailed("链接或自动认领状态已变化，未提交")
            label = "采集并自动认领" if targets else "开始采集"
            submit = self.page.get_by_role("button", name=label, exact=True)
            stage = "等待采集按钮"
            await submit.wait_for()
            if not self._on_capture_page():
                raise self._capture_location_error()
        except CollectionFailure:
            raise
        except Exception as error:
            detail = str(error) if isinstance(error, PageOperationFailed) else (
                f"{stage}未就绪（{type(error).__name__}），未提交"
            )
            cause = error.__cause__ or error
            hint = _safe_hint(str(cause).split("Call log:")[0])
            evidence = await self._claim_failure_screenshot()
            raise PageOperationFailed(f"{detail}。{hint}。{evidence}") from error
        try:
            await submit.click()
            progress = self.page.get_by_role("dialog", name="自动采集")
            await progress.get_by_text(re.compile("状态[：:]采集完成")).wait_for(timeout=90000 + 15000 * (len(links) - 1))
            await progress.get_by_role("button", name="关闭", exact=True).click()
        except CollectionFailure:
            raise
        except Exception as error:
            raise PageResultUnknown("采集提交未确认 " + await self._notice()) from error

    async def _open_auto_claim_settings(self, auto):
        if not await auto.is_checked():
            await self._shop_step("勾选自动认领", auto.check)

        dialog = self.page.get_by_role("dialog", name=CLAIM_DIALOG)
        if not await dialog.is_visible():
            controls = self.page.locator(".outoSendBox").filter(has=auto).locator("..")
            settings = controls.get_by_text("设置", exact=True)
            await self._shop_step("点击自动认领旁边的设置", lambda: settings.click(timeout=6500))

    async def _claim_failure_screenshot(self):
        try:
            root = getattr(getattr(self, "failure_screenshots", None), "directory", None)
            if not root:
                return "未启用诊断截图"
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            image = await self.page.screenshot(timeout=4000, mask=[
                self.page.locator("header, input, textarea, .shop-con, .d-tag-group-item"),
            ])
            path = root / f"claim-{uuid4().hex[:16]}.png"
            with open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
                file.write(image)
            return f"截图 {path.name}"
        except Exception as error:
            return f"截图失败（{type(error).__name__}）"

    async def claim(self, source_url, shop):
        await self.claim_many(source_url, (shop,))

    async def claim_many(self, source_url, targets):
        try:
            dialog = await self._prepare_claim(source_url, targets)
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

    async def _prepare_claim(self, source_url, targets):
        row = await self._find_capture_row(source_url)
        if row is None:
            raise PageOperationFailed("通用采集箱未找到来源商品")
        row_id = await row.get_attribute("rowid")
        if not row_id or not re.fullmatch(r"[A-Za-z0-9_-]+", row_id):
            raise PageOperationFailed("通用采集箱行标识无法确认")
        action = self.page.locator(f'tr[rowid="{row_id}"]').get_by_text("认领", exact=True).filter(visible=True)
        await action.click()
        return await self._select_targets(targets)

    async def _shop_step(self, stage, operation, *, retry=True):
        from playwright.async_api import Error as BrowserError
        start = monotonic()
        for attempt in range(1, 3 if retry else 2):
            try:
                return await operation()
            except BrowserError as exc:
                info = []
                for selector, label in (("#dPageLoading:visible", "页面加载中"),
                                        (".guide-overlay:visible", "新手引导"),
                                        (NOTICE_CLOSE, "公告")):
                    try:
                        if await self.page.locator(selector).count():
                            info.append(label)
                    except BrowserError:
                        break
                if "intercepts pointer events" in str(exc):
                    info.append("点击被遮挡")
                if "strict mode violation" in str(exc):
                    info.append("匹配多个控件")
                if "not enabled" in str(exc):
                    info.append("控件禁用")
                reason = "、".join(info) or "未确认控件状态"
                message = f"{stage}，第 {attempt} 次，累计 {monotonic()-start:.1f} 秒，{reason}（{type(exc).__name__}）"
                logging.getLogger(__name__).warning("dx shop %s", message)
                if not retry or attempt == 2 or self.page.is_closed():
                    raise PageOperationFailed(message + "，未提交") from exc
                await asyncio.sleep(0.8)

    async def _select_targets(self, targets):
        dialog = self.page.get_by_role("dialog", name=CLAIM_DIALOG)
        await self._shop_step("等待选择店铺弹窗", lambda: dialog.wait_for(timeout=7000))

        def count_label(n):
            return dialog.get_by_text(re.compile(rf"^\s*已选\s*[（(]\s*{n}\s*[）)]\s*$")).first

        async def select_platform(label):
            tab = dialog.locator(".platform-btn").filter(has_text=re.compile(rf"^\s*{re.escape(label)}\s*$"))
            await self._shop_step(f"切换平台 {label}", lambda: tab.click(timeout=6500))

        platforms = list(dict.fromkeys(shop.platform for shop in targets))
        if len(platforms) == 1:
            await select_platform(DRAFTS[platforms[0]][0])
        # Wait for the platform list before reading selections. The dialog initially shows all platforms.
        async def checkbox(shop):
            target = dialog.get_by_role("checkbox", name=shop.shop_id, exact=True)
            await self._shop_step(f"定位店铺 {shop.shop_id}", lambda: target.wait_for(timeout=7000))
            return target

        same = len(platforms) == 1
        if same:
            for shop in targets:
                target = await checkbox(shop)
                if not await self._shop_step(f"核对店铺 {shop.shop_id}", lambda: target.is_checked(timeout=4000)):
                    same = False
            same = same and await count_label(len(targets)).is_visible()
        if not same:
            if not await count_label(0).is_visible():
                await self._shop_step("重置原店铺选择", lambda: dialog.get_by_text("重置", exact=True).click(timeout=5000))
                await self._shop_step("核对重置后已选 0 家", lambda: count_label(0).wait_for(timeout=5000))
            for platform in platforms:
                await select_platform(DRAFTS[platform][0])
                for shop in targets:
                    if shop.platform == platform:
                        target = await checkbox(shop)
                        await self._shop_step(f"勾选店铺 {shop.shop_id}", lambda: target.check(timeout=6500))
        duplicate = dialog.get_by_role("checkbox", name="已认领至相同店铺的产品不再认领")
        await self._shop_step("启用同店不重复认领", lambda: duplicate.check(timeout=6000))
        await self._shop_step(f"核对已选 {len(targets)} 家店铺", lambda: count_label(len(targets)).wait_for(timeout=6000))
        if len(platforms) == 1:
            for shop in targets:
                target = await checkbox(shop)
                if not await self._shop_step(f"复核店铺 {shop.shop_id}", lambda: target.is_checked(timeout=4000)):
                    raise PageOperationFailed(f"目标店铺 {shop.shop_id} 未勾选，未提交")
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


async def collect_and_claim(request, _job_id, *, auth_dir, executable, reuse_only=False, report=None):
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
            adapter.failure_screenshots = pages.screenshots
            if report:
                pages.report = lambda message: report(_job_id, message)
            previous_stage, stage_started = "", monotonic()

            def editor_progress(stage):
                nonlocal previous_stage, stage_started
                now = monotonic()
                logging.getLogger(__name__).warning(
                    "dx job=%s editor_stage=%s previous=%s previous_elapsed_ms=%d",
                    _job_id, stage, previous_stage or "-", (now - stage_started) * 1000,
                )
                previous_stage, stage_started = stage, now
                pages.report(f"{stage}中 {pages.position}")
            adapter.editor_progress = editor_progress
            if not refresh and not reuse_only:
                page.set_default_navigation_timeout(45000)
                results = await process_grouped(pages, listings, list(draft_names))
            else:
                results = await process_pending_batch(
                    pages, listings, list(draft_names), refresh_records=refresh,
                )
            return {"items": [
                {**pages.output(row), "category": adapter.categories.get((row.source_url, row.shop))}
                for row in results
            ]}
        else:
            pages = TracedPages(DianxiaomiPages(page, draft_names), _job_id, reuse_only=reuse_only)
            pages.pages.failure_screenshots = pages.screenshots
        results = await process_claim_batch(pages, request["source_urls"], list(draft_names))
        return {"items": [pages.output(row) for row in results]}

    return await run_browser_job(ORIGIN + CAPTURE_PATH, run, options=BrowserJobOptions(
        # Crawlee requires a finite watchdog. Allow all step attempts and cleanup per pair.
        handler_timeout_seconds=600 + 1800 * len(request["source_urls"]) * len(request["shops"]),
        executable=executable, storage_state=state, locale="zh-CN",
        launch_args=("--no-sandbox", *browser_proxy_args("dianxiaomi")),
    ))
