"""为单个批次管理浏览器生命周期，复用 Amazon 解析流程。"""

import asyncio
import os
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import urlsplit

from app.plugin.infra.crawler.diagnostics import exception_facts
from app.plugin.infra.crawler.http import MAX_VERIFICATION_RETRY_AFTER_SECONDS, retry_after_seconds

from .authorized_session import configured_session
from .assistance import manual_status
from .diagnostics import capture_failure
from .runtime import CURRENT_ASSISTANCE, CURRENT_CHECKPOINT, CURRENT_SESSION, pace
from .schema import CollectionIssue, CollectionRequest, CollectionResult
from .service import EXTRACT, CollectionBlocked, collect, entry_url, snapshot, verify_delivery

SEARCH_READY = "[data-component-type='s-search-result'] h2,#captchacharacters,form[action*='checkpoint'],form[action*='validateCaptcha'],#search .s-no-results"


async def run_retained_browser(url, handle, *, prepare, on_error, options, wait_for_operator=False):
    """Own the page until the batch ends, including a paused handler clock."""
    from playwright.async_api import async_playwright

    from app.plugin.infra.crawler.engine import direct_browser_environment

    async with async_playwright() as playwright:
        browser = None
        context = SimpleNamespace(page=None, response=None)
        try:
            browser = await playwright.chromium.launch(
                executable_path=options.executable, headless=False,
                args=list(options.launch_args), env=direct_browser_environment(),
            )
            session = await browser.new_context(locale=options.locale, storage_state=options.storage_state)
            context.page = await session.new_page()
            await prepare(context)
            context.response = await context.page.goto(
                url, wait_until=options.navigation_wait_until, timeout=options.navigation_timeout_seconds * 1000,
            )
            if context.response is not None and context.response.status >= 400:
                headers = context.response.headers
                retry_after = retry_after_seconds(headers.get("retry-after"))
                if (headers.get("x-amzn-waf-action") != "captcha" and not wait_for_operator
                        and not manual_status(CURRENT_ASSISTANCE.get(), context.response.status, retry_after)):
                    raise NavigationHTTPError(context.response.status, retry_after)
            return await handle(context)
        except Exception as error:
            return await on_error(context, error)
        finally:
            if browser:
                await browser.close()

class NavigationHTTPError(RuntimeError):
    def __init__(self, status_code: int, retry_after=None) -> None:
        super().__init__(f"目标站入口返回 HTTP {status_code}")
        self.status_code = status_code
        self.retry_after_seconds = retry_after


async def initialize_market(page, request: CollectionRequest, browser=None) -> None:
    """仅在搜索页地区不符时，通过正常首页调整配送条件。"""
    home = "https://www.amazon.com/"
    await pace(request.interval_seconds)
    response = await page.goto(home, wait_until="commit", timeout=30000)
    browser = browser or PlaywrightPageBrowser(page)
    browser.record_navigation(response, home)
    browser.verify_host(home)
    if response is not None:
        if response.headers.get("x-amzn-waf-action") == "captcha":
            await capture_failure(browser, stage="market_context", code="captcha", message="首页要求人工验证")
            assistance = CURRENT_ASSISTANCE.get()
            if assistance is None or not await assistance(browser, "captcha"):
                raise CollectionBlocked("captcha", "页面要求人工验证，采集已暂停")
        elif response.status >= 400:
            retry_after = retry_after_seconds(response.headers.get("retry-after"))
            assistance = CURRENT_ASSISTANCE.get()
            if not manual_status(assistance, response.status, retry_after) or not await assistance(browser, f"http_{response.status}"):
                raise NavigationHTTPError(response.status, retry_after)
    # Amazon can render its controls while a document resource keeps DCL pending.
    # Continue only after real market controls or a recognizable challenge appears.
    await page.wait_for_selector(
        "#nav-global-location-popover-link,#captchacharacters,form[action*='checkpoint'],form[action*='validateCaptcha']",
        state="visible", timeout=20000,
    )
    # 只等待页面自身的正常脚本初始化，不求解或重复提交挑战。
    await asyncio.sleep(10)
    await verify_delivery(browser, request.postal_code)
    await asyncio.sleep(request.interval_seconds)
    await pace(request.interval_seconds)


class PlaywrightPageBrowser:
    def __init__(self, page, timeout: float = 40, preloaded_url: str | None = None, market_request=None):
        self.page, self.timeout = page, timeout
        self.preloaded_url = preloaded_url
        self.navigation_info = {"requested_url": preloaded_url}
        self.market_request = market_request

    def record_navigation(self, response, requested_url):
        chain = []
        previous = getattr(response, "request", None)
        while previous is not None and len(chain) < 20:
            url = getattr(previous, "url", None)
            if not isinstance(url, str):
                break
            chain.append(url)
            previous = getattr(previous, "redirected_from", None)
        retry_after = getattr(response, "headers", {}).get("retry-after") if response else None
        self.navigation_info = {
            "requested_url": requested_url,
            "http_status": getattr(response, "status", None),
            "redirects": list(reversed(chain)),
            "retry_after_seconds": retry_after_seconds(retry_after),
            "verification_retry_after_seconds": retry_after_seconds(retry_after, limit=MAX_VERIFICATION_RETRY_AFTER_SECONDS),
        }

    def verify_host(self, target: str):
        expected = (urlsplit(target).hostname or "").removeprefix("www.")
        actual = (urlsplit(self.page.url).hostname or "").removeprefix("www.")
        if not expected or actual != expected:
            raise CollectionBlocked("unexpected_host", "页面跳转到其他站点，已暂停采集")

    async def navigate(self, url: str, *, reuse_preloaded: bool = True) -> None:
        # 初始搜索页已由 Crawlee 加载，避免立即重复请求而破坏访问间隔。
        preloaded, self.preloaded_url = self.preloaded_url, None
        if reuse_preloaded and preloaded == url:
            self.verify_host(url)
            return
        from playwright.async_api import Error
        from playwright.async_api import TimeoutError as PageTimeout

        try:
            self.navigation_info = {"requested_url": url}
            await pace()
            response = await self.page.goto(url, wait_until="commit", timeout=self.timeout * 1000)
            self.record_navigation(response, url)
            self.verify_host(url)
            # 等待真实内容或验证页出现，不通过附加导航轮询页面。
            try:
                selector = "#productTitle,#captchacharacters,form[action*='checkpoint']" if "/dp/" in url else SEARCH_READY
                await self.page.wait_for_selector(selector, timeout=20000)
            except PageTimeout:
                pass  # 交给统一解析器区分页面缺失及验证，不把 DOM 超时冒充 HTTP 拒绝。
        except Error as error:
            raise RuntimeError("浏览器页面加载失败，保留此前观测") from error

    async def evaluate(self, expression: str):
        from playwright.async_api import Error

        for attempt in range(2):
            try:
                return await self.page.evaluate(expression)
            except Error as error:
                navigation_race = 'Execution context was destroyed' in str(error)
                if attempt == 0 and expression == EXTRACT and navigation_race and not self.page.is_closed():
                    try:
                        await self.page.wait_for_load_state('domcontentloaded', timeout=10000)
                        await self.page.wait_for_selector('body', timeout=10000)
                        continue
                    except Error as wait_error:
                        raise RuntimeError('浏览器导航尚未完成，保留此前观测') from wait_error
                raise RuntimeError("浏览器页面解析失败，保留此前观测") from error

    async def configure_delivery(self, postal_code: str):
        """Use visible native controls; verify the resulting page in the caller."""
        from playwright.async_api import TimeoutError as PageTimeout

        self.verify_host('https://www.amazon.com/')
        if urlsplit(self.page.url).path.rstrip('/') == '/s':
            if self.market_request is None:
                raise CollectionBlocked('delivery_unverified', '缺少任务市场配置，无法调整配送地区')
            return_url = self.page.url
            await initialize_market(self.page, self.market_request, browser=self)
            await self.navigate(return_url)
            return
        try:
            self.navigation_info['interaction_stage'] = 'open_delivery'
            await self.page.locator('#nav-global-location-popover-link:visible').first.click(timeout=10000)
            self.navigation_info['interaction_stage'] = 'fill_postal_code'
            await self.page.locator('#GLUXZipUpdateInput:visible').first.fill(postal_code, timeout=15000)
            self.navigation_info['interaction_stage'] = 'apply_postal_code'
            apply = self.page.locator('#GLUXZipUpdate input:visible,#GLUXZipUpdate button:visible').first
            await apply.click(timeout=10000)
            try:
                await self.page.wait_for_function("""code => document.querySelector('#glow-ingress-block')?.innerText.includes(code)
                    || [...document.querySelectorAll('#GLUXConfirmClose')].some(e => e.getClientRects().length)""",
                    arg=postal_code, timeout=15000)
            except PageTimeout:
                checked = await snapshot(self)
                if postal_code not in (checked.get('delivery') or ''):
                    # The asynchronously bound widget can drop its first Apply click.
                    # Retry the same ordinary control once, then verify real page content.
                    await apply.click(timeout=10000)
            confirmation = self.page.locator('#GLUXConfirmClose:visible').first
            if await confirmation.count() and await confirmation.is_visible():
                await confirmation.click(timeout=5000)
            self.navigation_info['interaction_stage'] = 'verify_delivery_header'
            confirmed = "code => document.querySelector('#glow-ingress-block')?.innerText.includes(code)"
            try:
                await self.page.wait_for_function(confirmed, arg=postal_code, timeout=15000)
            except PageTimeout:
                # Amazon may apply the location cookie without refreshing its header.
                # Reload once, then verify real content; never resubmit the form.
                target = self.page.url
                response = await self.page.reload(wait_until='commit', timeout=30000)
                self.record_navigation(response, target)
                self.verify_host(target)
                try:
                    await self.page.wait_for_selector(
                        '#glow-ingress-line2,#captchacharacters,form[action*="checkpoint"],form[action*="validateCaptcha"]',
                        state='visible', timeout=20000)
                except PageTimeout:
                    # A challenge can render without one of the known controls.
                    pass
                await snapshot(self)
                await self.page.wait_for_function(confirmed, arg=postal_code, timeout=15000)
        except PageTimeout as error:
            raise TimeoutError('配送地区可见控件确认超时') from error


def check_runtime() -> None:
    from app.plugin.infra.crawler.engine import check_runtime as check_shared_runtime
    check_shared_runtime()


def navigation_failure(
    request: CollectionRequest, error: Exception, started: datetime, *, initial_navigation: bool = True,
) -> CollectionResult:
    original = getattr(error, "original_error", error)
    if isinstance(original, CollectionBlocked):
        return CollectionResult(
            request=request, protocol_version=2, engine="crawlee", started_at=started, finished_at=datetime.now(UTC),
            status="blocked", issues=[CollectionIssue(stage="market_context", code=original.code, message=str(original))],
        )
    status = getattr(original, "status_code", None)
    known_status = type(status) is int and 400 <= status <= 599
    facts = exception_facts(error)
    code, message = "navigation_failed", "初始页面加载失败，未取得明确原因"
    if known_status:
        code, message = f"http_{status}", f"目标站入口返回 HTTP {status}，本批已停止，请检查目标站访问与网络条件"
    elif facts["browser_failure"]:
        code = facts["browser_failure"]
        message = {"browser_closed": "采集浏览器提前关闭", "page_crashed": "采集页面崩溃"}[code]
    elif initial_navigation and facts["network_code"] == "ERR_TIMED_OUT":
        code, message = "navigation_timeout", "初始页面导航超时，未取得 HTTP 状态码"
    elif facts["network_code"]:
        code, message = "navigation_network_error", f"初始页面导航出现连接错误（{facts['network_code']}）"
    elif "TimeoutError" in facts["exception_chain"]:
        if initial_navigation:
            code, message = "navigation_timeout", "初始页面导航超时，未取得 HTTP 状态码"
        else:
            code, message = "collection_failed", "页面已进入采集处理，等待内容或处理结果超时"
    return CollectionResult(
        request=request, protocol_version=2, engine="crawlee", started_at=started, finished_at=datetime.now(UTC),
        status="blocked" if known_status and status in {401, 403, 429} else "failed",
        issues=[CollectionIssue(
            stage="browser", code=code, message=message,
            retry_after_seconds=getattr(original, "retry_after_seconds", None),
        )],
    )


async def collect_with_crawlee(request: CollectionRequest, executable: str | None = None) -> CollectionResult:
    from app.plugin.infra.crawler.engine import BrowserJobOptions, run_browser_job

    started = datetime.now(UTC)
    checkpoint = CURRENT_CHECKPOINT.get()
    store = configured_session() or CURRENT_SESSION.get()
    try:
        saved_session = store.load() if store else None
        if checkpoint is None and store is not None and saved_session is None and os.environ.get('SELECTION_GUEST_BOOTSTRAP') == 'native':
            from app.plugin.infra.crawler.session import GuestSessionStore
            if isinstance(store, GuestSessionStore):
                from .guest_bootstrap import bootstrap_guest
                saved_session = await bootstrap_guest(request, store)
    except CollectionBlocked as error:
        return navigation_failure(request, error, started)
    # Leave room for verification at both the search entry and a subsequent page.
    assistance = CURRENT_ASSISTANCE.get()
    reopen = checkpoint.reopen if checkpoint is not None else None
    target_url = reopen["url"] if reopen else entry_url(request)
    network_reopen = reopen is not None and reopen["code"] == "navigation_timeout"
    assistance_budget = 1200 if assistance is not None else 0
    navigation_steps = request.max_pages + request.max_products + 4
    handler_budget = navigation_steps * (request.interval_seconds + 45) * 2 + assistance_budget
    entry_page = None
    handler_started = False

    async def prepare(context):
        # Remember the actual page for navigation-time failures; Crawlee may
        # pass only BasicCrawlingContext to its failure handler.
        nonlocal entry_page
        entry_page = context.page
        await pace(request.interval_seconds)

    async def collect_request(context):
        nonlocal handler_started
        handler_started = True
        browser = PlaywrightPageBrowser(context.page, preloaded_url=target_url, market_request=request)
        response = getattr(context, "response", None)
        browser.record_navigation(response, target_url)
        if reopen:
            needs_postal = reopen["code"] in {"delivery_unverified", "delivery_changed"}
            if not await assistance(browser, reopen["code"], postal_code=request.postal_code if needs_postal else None):
                raise CollectionBlocked(reopen["code"], "原批次仍等待人工验证")
        elif response is not None and response.headers.get('x-amzn-waf-action') == 'captcha':
            await capture_failure(browser, stage='market_context', code='captcha', message='搜索页要求人工验证')
            if assistance is None or not await assistance(browser, 'captcha'):
                raise CollectionBlocked('captcha', '搜索页要求人工验证，采集已暂停')
        if target_url == entry_url(request) and not reopen:
            status = response.status if response is not None else 0
            if not manual_status(assistance, status, browser.navigation_info.get("retry_after_seconds")):
                await context.page.wait_for_selector(
                    "#productTitle,#captchacharacters,form[action*='checkpoint']" if request.target_asins else SEARCH_READY,
                    state='visible', timeout=30000,
                )
        result = await collect(request, browser)
        if any(i.code in {'browser_closed', 'page_crashed'} for i in result.issues):
            return result  # Preserve collected evidence without touching a closed browser.
        if store:
            unsafe = {"captcha", "human_verification", "access_denied", "login_required", "age_verification", "unexpected_host", "delivery_changed", "currency_unverified"}
            if result.status in {"completed", "partial"} and not any(i.code in unsafe or i.code.startswith("http_") for i in result.issues):
                store.save(await context.page.context.storage_state())
            else:
                store.discard()
        return result

    async def handle(context):
        if assistance is None:
            return await collect_request(context)
        async with asyncio.timeout(handler_budget) as deadline:
            assistance.handler_deadline = deadline
            try:
                return await collect_request(context)
            finally:
                assistance.handler_deadline = None

    async def failed(context, error):
        result = navigation_failure(request, error, started, initial_navigation=not handler_started)
        page = getattr(context, 'page', None) or entry_page
        browser = PlaywrightPageBrowser(page, preloaded_url=entry_url(request)) if page is not None else None
        result.issues[0].diagnostic_ref = await capture_failure(
            browser, stage="browser", code=result.issues[0].code, message=result.issues[0].message, error=error,
        )
        if network_reopen and not handler_started and page is not None and not page.is_closed():
            if result.issues[0].diagnostic_ref:
                checkpoint.data["diagnostic_ref"] = result.issues[0].diagnostic_ref
            return await handle(context)
        if store:
            store.discard()
        return result

    retains_page = getattr(assistance, "live_desktop", False) is True
    runner = run_retained_browser if retains_page else run_browser_job
    result = await runner(
        target_url, handle, prepare=prepare, on_error=failed,
        options=BrowserJobOptions(executable=executable, storage_state=saved_session,
            navigation_wait_until='commit', navigation_timeout_seconds=20 if network_reopen else 60,
            handler_timeout_seconds=handler_budget + (MAX_VERIFICATION_RETRY_AFTER_SECONDS if assistance is not None else 0)),
        **({"wait_for_operator": True} if reopen else {}),
    )
    result.protocol_version, result.engine = 2, "playwright" if retains_page else "crawlee"
    return result
