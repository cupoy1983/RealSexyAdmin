"""Prepare anonymous market cookies; never uses a saved account or personal profile."""
import tempfile
from pathlib import Path

from app.plugin.infra.crawler.native_login import NativeLoginManager

from .diagnostics import capture_failure
from .service import CollectionBlocked, search_url, verify_delivery


async def bootstrap_guest(request, store):
    # Imports here avoid the adapter/market-initialization dependency cycle.
    from .crawlee_engine import PlaywrightPageBrowser, SEARCH_READY

    with tempfile.TemporaryDirectory(prefix='selection-anonymous-') as directory:
        manager = NativeLoginManager({'amazon': {'name': 'Amazon US',
            'url': search_url(request.keyword, request.start_page),
            'domains': ['amazon.com', 'www.amazon.com']}}, Path(directory) / 'auth')
        browser = None
        try:
            await manager.start_native('amazon', 'guest-bootstrap')
            page = manager.context.pages[0]
            browser = PlaywrightPageBrowser(page, market_request=request)
            await page.wait_for_selector(SEARCH_READY, state='visible', timeout=30000)
            await verify_delivery(browser, request.postal_code)
            signals = await page.evaluate("""() => {
                const text=document.querySelector('#nav-link-accountList-nav-line-1')?.textContent?.trim()||'';
                return {present:!!text, signed:!!text&&!/sign in/i.test(text),
                    signout:!!document.querySelector('#nav-item-signout,a[href*="/gp/flex/sign-out"]')};
            }""")
            if not signals.get('present') or signals.get('signed') or signals.get('signout'):
                raise CollectionBlocked('guest_unverified', '未能确认未登录游客，未导出任何状态')
            store.save(await page.context.storage_state())
            return store.load()
        except BaseException as error:
            await capture_failure(browser, stage='guest_bootstrap',
                code=getattr(error, 'code', 'guest_bootstrap_failed'),
                message='游客市场环境准备未完成，未使用个人账号', error=error)
            raise
        finally:
            try:
                await manager.close()
            finally:
                playwright = getattr(manager, 'playwright', None)
                if playwright is not None:
                    await playwright.stop()
