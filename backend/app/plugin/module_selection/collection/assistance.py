"""只在真人明确操作时处理验证，持续使用当前页面及有效批次。"""

import asyncio
import contextlib
import time
from urllib.parse import urlsplit

import httpx

from app.plugin.infra.crawler.http import MAX_VERIFICATION_RETRY_AFTER_SECONDS, retry_after_seconds
from app.plugin.infra.crawler.interactive import frame, interact

from .runtime import CURRENT_GATE, NAVIGATION_COOLDOWN_SECONDS


class HumanAssistance:
    def __init__(self, client, path, token, timeout=600):
        self.client, self.path, self.token, self.timeout = client, path, token, timeout
        self.used = False
        self.resolved = False
        self.outcome = None
        self.handler_deadline: asyncio.Timeout | None = None

    async def exchange(self, payload=None):
        body = {"token": self.token}
        if payload is not None:
            body["secret"] = payload
        response = await self.client.post(self.path + "/heartbeat", json=body)
        response.raise_for_status()
        body = response.json()
        if body.get("code") != 0:
            raise RuntimeError("后台拒绝人工接管续约")
        return (body.get("data") or {}).get("secret")

    async def __call__(self, browser, code, *, postal_code=None):
        page = getattr(browser, "page", None)
        if page is None or (self.used and not self.resolved):
            return False
        self.used = True
        self.resolved = False
        self.outcome = "timeout"
        deadline, seen = time.monotonic() + self.timeout, set()
        message = (f"请在当前页面确认美国配送邮编 {postal_code}，然后点击继续采集"
                   if postal_code else "请在当前页面完成人工验证，然后点击继续采集")
        from .service import EXTRACT

        previous_navigation = getattr(browser, "navigation_info", {})
        retry_after = previous_navigation.get("verification_retry_after_seconds") or previous_navigation.get("retry_after_seconds") or 0

        def capture_retry_after(response):
            nonlocal retry_after
            host = urlsplit(response.url).hostname or ""
            if (
                (host == "amazon.com" or host.endswith(".amazon.com"))
                and response.request.is_navigation_request()
                and response.frame == page.main_frame
            ):
                advised = retry_after_seconds(response.headers.get("retry-after"), limit=MAX_VERIFICATION_RETRY_AFTER_SECONDS)
                retry_after = max(retry_after, advised or 0)

        observe = callable(getattr(page, "on", None)) and callable(getattr(page, "remove_listener", None))
        if observe:
            page.on("response", capture_retry_after)
        try:
            while time.monotonic() < deadline:
                browser.verify_host("https://www.amazon.com/")
                data = await browser.evaluate(EXTRACT)
                if data.get("blocked") not in {None, "captcha", "human_verification"}:
                    self.outcome = "blocked"
                    return False
                masks = "input[type=password],input[type=email],#nav-link-accountList"
                if postal_code is None:
                    # Amazon's promotional countdown changes every second. It
                    # is unrelated to verification but otherwise invalidates
                    # every displayed frame before a human can click it.
                    masks += ",#navbar"
                payload = {"state": "waiting", "code": code, "message": message,
                           **await frame(page, masks)}
                command = await self.exchange(payload)
                if command and command.get("id") not in seen:
                    seen.add(command.get("id"))
                    action = command["action"]
                    if action == "stop":
                        self.outcome = "stopped"
                        return False
                    if action == "resume":
                        checked = await browser.evaluate(EXTRACT)
                        delivery_matches = postal_code is None or postal_code in (checked.get("delivery") or "")
                        if not checked.get("blocked") and delivery_matches:
                            self.resolved = True
                            self.outcome = "resolved"
                            break
                        message = (f"页面尚未确认配送邮编 {postal_code}，请处理完成后再点击继续"
                                   if not delivery_matches else "页面仍需要验证，请处理完成后再点击继续")
                    else:
                        await interact(page, command)
                await asyncio.sleep(2)
        except Exception:
            self.outcome = "local_error"
            return False
        finally:
            if observe:
                page.remove_listener("response", capture_retry_after)
            with contextlib.suppress(httpx.HTTPError, RuntimeError):
                await self.exchange({"state": "closed", "code": code})
        if not self.resolved:
            return False
        await self.cooldown_after_verification(retry_after)
        return True

    async def cooldown_after_verification(self, retry_after: int) -> None:
        gate = CURRENT_GATE.get()
        delay = max(NAVIGATION_COOLDOWN_SECONDS, retry_after, gate.remaining if gate is not None else 0)
        if gate is not None:
            gate.cooldown(delay, "verification_resolved")
        if self.handler_deadline is not None:
            deadline = self.handler_deadline.when()
            if deadline is not None:
                self.handler_deadline.reschedule(deadline + delay)
        print(f"{self.path}：验证已通过，等待 {delay:.0f} 秒后继续同一批次。", flush=True)
        await asyncio.sleep(delay)
        try:
            await self.exchange()
        except (httpx.HTTPError, RuntimeError) as error:
            raise RuntimeError("验证通过后无法确认采集租约，已停止续采") from error
