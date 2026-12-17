"""只在真人明确操作时处理验证，持续使用当前页面及有效批次。"""

import asyncio
import re
import time
from urllib.parse import parse_qs, urlsplit

import httpx

from app.plugin.infra.crawler.http import MAX_VERIFICATION_RETRY_AFTER_SECONDS, retry_after_seconds
from app.plugin.infra.crawler.interactive import frame, interact

from .desktop import relay_display
from .dispatch_progress import amazon_page
from .runtime import CURRENT_GATE, NAVIGATION_COOLDOWN_SECONDS

ASSISTANCE_RETRY_REASON = "assistance_local_error"
ASSISTANCE_RETRY_SECONDS = 5
ASSISTANCE_FRAME_TIMEOUT_MS = 12000
DETAIL_PATH = re.compile(r"/(?:dp|gp/product)/([A-Z0-9]{10})(?:/|$)")


def log_local_error(path, phase, error):
    status = f"，HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else ""
    print(f"{path}：人工验证协助异常，阶段 {phase}，{type(error).__name__}{status}。", flush=True)


def manual_status(assistance, status, retry_after):
    return hasattr(getattr(assistance, "client", None), "begin_verification") and (
        status in {401, 403, 429} or (status >= 400 and retry_after is not None)
    )


def matches_collection_page(current_url, original_url):
    current = urlsplit(amazon_page(current_url or "") or "")
    original = urlsplit(original_url)
    if original.path.rstrip("/") == "/s":
        if current.path.rstrip("/") != "/s":
            return False
        actual, expected = parse_qs(current.query), parse_qs(original.query)
        return actual.get("k") == expected.get("k") and actual.get("page", ["1"]) == expected.get("page", ["1"])
    actual_product = DETAIL_PATH.search(current.path)
    expected_product = DETAIL_PATH.search(original.path)
    return bool(actual_product and expected_product and actual_product[1] == expected_product[1])


def verification_message(data, expected_postal, *, detail_required, current_url, requested_url, search_url=None):
    if data.get("blocked"):
        return "页面仍需要验证，请处理后再点击继续"
    if expected_postal and expected_postal not in (data.get("delivery") or ""):
        return f"请在原浏览器确认配送邮编 {expected_postal} 后再点击继续"
    rendered_url = urlsplit(data.get("page_url") or current_url) if search_url or detail_required else None
    if search_url:
        if not matches_collection_page(rendered_url.geturl(), search_url):
            return "原搜索结果未能打开，批次仍在等待。可再次点击继续复核。"
        return None if any(card.get("asin") and card.get("title") for card in data.get("cards") or []) else (
            "原搜索页尚未显示商品结果，请检查页面后再点击继续"
        )
    if detail_required:
        if rendered_url.scheme != "https" or rendered_url.hostname not in {"amazon.com", "www.amazon.com"}:
            return "请回到 Amazon 美国站的商品详情页后再点击继续。"
        current = DETAIL_PATH.search(rendered_url.path)
        requested = DETAIL_PATH.search(urlsplit(requested_url).path)
        detail = data.get("detail") or {}
        if not current:
            return "请在原浏览器打开可正常访问的 Amazon 商品详情页后再点击继续"
        if requested and current[1] != requested[1]:
            return f"原商品 {requested[1]} 未能打开，批次仍在等待。可再次点击继续复核。"
        # Availability can be verified before the stricter ASIN extraction used by collect().
        if not detail.get("title"):
            return "未识别到商品详情页标题。请等页面加载完成后再点击继续。"
    return None


class HumanAssistance:
    def __init__(self, client, path, token, timeout=600):
        self.client, self.path, self.token, self.timeout = client, path, token, timeout
        self.used = False
        self.resolved = False
        self.outcome = None
        self.retry_reason = None
        self.handler_deadline: asyncio.Timeout | None = None
        self.live_desktop = getattr(client, "live_desktop", False) is True
        self.desktop_episode = 0

    async def exchange(self, payload=None, *, retry_notice=None):
        body = {"token": self.token}
        if retry_notice is not None:
            body["retry_notice"] = retry_notice
        if payload is not None:
            body["secret"] = payload
        response = await self.client.post(self.path + "/heartbeat", json=body)
        response.raise_for_status()
        body = response.json()
        if body.get("code") != 0:
            raise RuntimeError("后台拒绝人工接管续约")
        return (body.get("data") or {}).get("secret")

    async def publish_status(self, state, code, **fields):
        return await self.exchange({"state": state, "code": code, "reload_supported": True, **fields})

    async def reload_original(self, browser, code):
        await self.publish_status("preparing", code, message="正在刷新原验证页面")
        browser.verify_host("https://www.amazon.com/")
        page = browser.page
        response = await page.reload(wait_until="commit", timeout=20000)
        browser.record_navigation(response, page.url)
        browser.verify_host("https://www.amazon.com/")

    async def __call__(self, browser, code, *, postal_code=None):
        page = getattr(browser, "page", None)
        if page is None or (self.used and not self.resolved):
            return False
        self.used = True
        self.resolved = False
        self.outcome = "timeout"
        deadline, seen = time.monotonic() + self.timeout, set()
        desktop = None
        if self.live_desktop:
            self.desktop_episode += 1
        last_contact = time.monotonic()
        timer = self.handler_deadline
        remaining = None
        if self.live_desktop and timer is not None and timer.when() is not None:
            remaining = max(0, timer.when() - asyncio.get_running_loop().time())
            timer.reschedule(None)
        announced = False
        resume_pending = False
        check_id = None
        continued = False
        expected_postal = postal_code or getattr(getattr(browser, "market_request", None), "postal_code", None)
        detail_required = code in {"captcha", "human_verification"} or (
            hasattr(self.client, "begin_verification") and code != "delivery_unverified"
        )
        message = (f"请在当前页面确认美国配送邮编 {postal_code}，然后点击继续采集"
                   if postal_code else "请在原浏览器完成人工验证，打开正常商品详情页后点击继续采集")
        desktop_failed = False
        from .service import EXTRACT, entry_url

        previous_navigation = getattr(browser, "navigation_info", {})
        requested_url = previous_navigation.get("requested_url") or getattr(page, "url", "")
        retry_after = previous_navigation.get("verification_retry_after_seconds") or previous_navigation.get("retry_after_seconds") or 0
        retry_until = time.monotonic() + retry_after
        begin_verification = getattr(self.client, "begin_verification", None)
        reject_verification = getattr(self.client, "reject_verification", None)
        return_url = None
        restored_page = False
        if begin_verification is not None:
            target = amazon_page(requested_url)
            target_path = urlsplit(target or "").path.rstrip("/")
            if (target_path == "/s" and parse_qs(urlsplit(target).query).get("k")) or DETAIL_PATH.search(target_path):
                return_url = target
            elif getattr(browser, "market_request", None) is not None:
                return_url = entry_url(browser.market_request)
        search_url = return_url if urlsplit(return_url or "").path.rstrip("/") == "/s" else None
        if return_url and not postal_code:
            message = "请在原浏览器完成 Amazon 验证后点击继续，系统会回到原采集页面复核。"

        def capture_retry_after(response):
            nonlocal retry_after, retry_until
            host = urlsplit(response.url).hostname or ""
            if (
                (host == "amazon.com" or host.endswith(".amazon.com"))
                and response.request.is_navigation_request()
                and response.frame == page.main_frame
            ):
                advised = retry_after_seconds(response.headers.get("retry-after"), limit=MAX_VERIFICATION_RETRY_AFTER_SECONDS)
                retry_after = max(retry_after, advised or 0)
                if advised:
                    retry_until = max(retry_until, time.monotonic() + advised)
                if begin_verification is not None:
                    browser.record_navigation(response, requested_url)
                    self.client.observe_retry_after(retry_after)

        observe = callable(getattr(page, "on", None)) and callable(getattr(page, "remove_listener", None))
        if observe:
            page.on("response", capture_retry_after)
        try:
            if begin_verification is not None:
                retry_after = begin_verification(code, return_url or requested_url, getattr(page, "url", ""), retry_after)
                retry_until = time.monotonic() + retry_after
            while self.live_desktop or time.monotonic() < deadline:
                try:
                    if self.live_desktop and not resume_pending:
                        phase = "desktop_wait"
                        if page.is_closed():
                            raise RuntimeError("原采集浏览器已退出")
                        if desktop is not None and desktop.done():
                            result, = await asyncio.gather(desktop, return_exceptions=True)
                            if isinstance(result, Exception):
                                log_local_error(self.path, "desktop_connection", result)
                                desktop_failed = True
                            desktop = None
                        command = await self.publish_status(
                            "desktop", code, message=message, episode=self.desktop_episode,
                            http_transport=getattr(self.client, "machine_mode", False) is True,
                            **({"desktop_failed": True} if desktop_failed else {}),
                        )
                        last_contact = time.monotonic()
                        if command and command.get("action") == "desktop":
                            desktop_failed = False
                            if desktop is not None:
                                desktop.cancel()
                                await asyncio.gather(desktop, return_exceptions=True)
                            desktop = asyncio.create_task(
                                relay_display(self.client, self.path, command["window"], command["ticket"])
                            )
                        elif command and command.get("action") == "resume":
                            check_id = command.get("check_id")
                            resume_pending = True
                            continue
                        elif command and command.get("action") == "stop":
                            self.outcome = "stopped"
                            return False
                        await asyncio.sleep(2)
                        continue
                    # On resume, an off-site or blank tab can return to the saved target
                    # without inspecting or accepting any content from the other page.
                    offsite_resume = resume_pending and return_url and not amazon_page(page.url)
                    phase = "verify_host"
                    if not offsite_resume:
                        browser.verify_host("https://www.amazon.com/")
                    if not announced and not self.live_desktop:
                        phase = "announce"
                        await self.publish_status("preparing", code, message="正在准备原验证页面")
                        announced = True
                    phase = "recheck_verification" if resume_pending else "inspect_page"
                    if offsite_resume:
                        data = {"page_url": page.url}
                    elif check_id:
                        async with asyncio.timeout(12):
                            data = await browser.evaluate(EXTRACT)
                    else:
                        data = await browser.evaluate(EXTRACT)
                    if resume_pending:
                        resume_pending = False
                        restored_page = False
                        message = None
                        rendered_url = data.get("page_url") or page.url
                        if return_url and not data.get("blocked") and not matches_collection_page(rendered_url, return_url):
                            remaining_wait = retry_until - time.monotonic()
                            if remaining_wait > 0:
                                message = f"Amazon 要求继续等待，请至少等待 {int(remaining_wait) + 1} 秒后再点击继续"
                            else:
                                async with asyncio.timeout(30):
                                    await browser.navigate(return_url, reuse_preloaded=False)
                                    data = await browser.evaluate(EXTRACT)
                                restored_page = True
                                status = browser.navigation_info.get("http_status")
                                if isinstance(status, int) and status >= 400 and not data.get("blocked"):
                                    message = f"原采集页面返回 HTTP {status}，请检查页面后再点击继续"
                        if message is None:
                            message = verification_message(
                                data, expected_postal, detail_required=detail_required, current_url=getattr(page, "url", ""),
                                requested_url=return_url or requested_url, search_url=search_url,
                            )
                        if message is None:
                            if desktop:
                                desktop.cancel()
                                await asyncio.gather(desktop, return_exceptions=True)
                                desktop = None
                            self.resolved = True
                            self.outcome = "resolved"
                            break
                        if self.live_desktop:
                            if check_id:
                                reject_verification(check_id, message)
                                check_id = None
                            continue
                    if data.get("blocked") not in {None, "captcha", "human_verification"}:
                        self.outcome = "blocked"
                        return False
                    masks = "input[type=password],input[type=email],#nav-link-accountList"
                    if postal_code is None and (
                        data.get("blocked") or expected_postal is None or expected_postal in (data.get("delivery") or "")
                    ):
                        # Amazon's promotional countdown changes every second. It
                        # is unrelated to verification but otherwise invalidates
                        # every displayed frame before a human can click it.
                        masks += ",#navbar"
                    phase = "capture_frame"
                    payload = {"state": "waiting", "code": code, "message": message, "reload_supported": True,
                               **await frame(page, masks, timeout_ms=ASSISTANCE_FRAME_TIMEOUT_MS)}
                    self.outcome = "timeout"
                    phase = "publish_frame"
                    command = await self.exchange(payload)
                    if command and command.get("id") not in seen:
                        seen.add(command.get("id"))
                        action = command["action"]
                        if action == "stop":
                            self.outcome = "stopped"
                            return False
                        if action == "resume":
                            resume_pending = True
                            continue
                        phase = "human_action"
                        if action == "reload":
                            await self.reload_original(browser, code)
                        else:
                            await interact(page, command)
                    await asyncio.sleep(2)
                except Exception as error:
                    log_local_error(self.path, phase, error)
                    if check_id and phase in {"verify_host", "recheck_verification"}:
                        message = ("Amazon 页面暂时无法打开。可再次点击继续复核。" if return_url else
                                   "暂时无法读取 Amazon 页面。请等页面加载完成，再点击继续采集。")
                        reject_verification(check_id, message)
                        check_id = None
                        resume_pending = False
                        continue
                    if self.live_desktop and phase == "desktop_wait" and isinstance(error, httpx.TransportError):
                        if time.monotonic() - last_contact < 270:
                            await asyncio.sleep(ASSISTANCE_RETRY_SECONDS)
                            continue
                    if phase == "verify_host":
                        if self.live_desktop:
                            resume_pending = False
                            message = "请回到正常的 Amazon 商品详情页，再点击继续采集"
                            continue
                        self.outcome = "blocked"
                        return False
                    rejected_lease = (
                        isinstance(error, httpx.HTTPStatusError)
                        and error.response.status_code in {401, 403, 404, 409}
                    )
                    retryable = phase == "capture_frame" or self.retry_reason is None
                    can_retry = not rejected_lease and retryable and (
                        self.live_desktop or time.monotonic() + ASSISTANCE_RETRY_SECONDS < deadline
                    )
                    if not can_retry:
                        self.outcome = "local_error"
                        return False
                    if self.retry_reason is None:
                        self.retry_reason = ASSISTANCE_RETRY_REASON
                        try:
                            await self.exchange(retry_notice=self.retry_reason)
                        except (httpx.HTTPError, RuntimeError) as notice_error:
                            # The result carries the notice for later delivery.
                            log_local_error(self.path, "retry_notice", notice_error)
                    if phase == "capture_frame":
                        self.outcome = "local_error"
                    await asyncio.sleep(ASSISTANCE_RETRY_SECONDS)
                    try:
                        if phase == "capture_frame":
                            pending = await self.publish_status("frame_unavailable", code, message="画面暂不可用，正在重试截图")
                        else:
                            pending = await self.exchange()
                    except (httpx.HTTPError, RuntimeError) as lease_error:
                        log_local_error(self.path, "confirm_retry_lease", lease_error)
                        self.outcome = "local_error"
                        return False
                    if pending and pending.get("action") == "reload" and pending.get("id") not in seen:
                        seen.add(pending.get("id"))
                        try:
                            await self.reload_original(browser, code)
                        except Exception as reload_error:
                            log_local_error(self.path, "human_action", reload_error)
            if self.resolved:
                if observe:
                    page.remove_listener("response", capture_retry_after)
                    observe = False
                if remaining is not None:
                    timer.reschedule(asyncio.get_running_loop().time() + remaining)
                await self.cooldown_after_verification(retry_after, code=code)
                resume_url = return_url or requested_url
                if not restored_page and detail_required and resume_url and resume_url != getattr(page, "url", ""):
                    await browser.navigate(resume_url)
                continued = True
        finally:
            if desktop:
                desktop.cancel()
                await asyncio.gather(desktop, return_exceptions=True)
            if remaining is not None and timer.when() is None:
                timer.reschedule(asyncio.get_running_loop().time() + remaining)
            if observe:
                page.remove_listener("response", capture_retry_after)
            try:
                await self.publish_status(
                    "closed", code, message="验证已完成，已继续同一批次" if continued else "原验证窗口已失效",
                )
            except (httpx.HTTPError, RuntimeError) as error:
                log_local_error(self.path, "close_frame", error)
        return self.resolved

    async def cooldown_after_verification(self, retry_after: int, *, code=None) -> None:
        gate = CURRENT_GATE.get()
        delay = max(NAVIGATION_COOLDOWN_SECONDS, retry_after, gate.remaining if gate is not None else 0)
        if gate is not None:
            gate.cooldown(delay, "verification_resolved")
        if self.handler_deadline is not None:
            deadline = self.handler_deadline.when()
            if deadline is not None:
                self.handler_deadline.reschedule(deadline + delay)
        print(f"{self.path}：验证已通过，等待 {delay:.0f} 秒后继续同一批次。", flush=True)
        if code is not None:
            await self.publish_status("cooldown", code, resume_at=time.time() + delay, message="验证已通过，等待冷却结束")
        await asyncio.sleep(delay)
        try:
            await self.exchange()
        except (httpx.HTTPError, RuntimeError) as error:
            raise RuntimeError("验证通过后无法确认采集租约，已停止续采") from error
        end_cooldown = getattr(self.client, "end_cooldown", None)
        if end_cooldown is not None:
            end_cooldown()
