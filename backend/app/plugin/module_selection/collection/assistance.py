"""只在真人明确操作时处理验证，持续使用当前页面及有效批次。"""

import asyncio
import time
from urllib.parse import urlsplit

import httpx

from app.plugin.infra.crawler.http import MAX_VERIFICATION_RETRY_AFTER_SECONDS, retry_after_seconds
from app.plugin.infra.crawler.interactive import frame, interact

from .runtime import CURRENT_GATE, NAVIGATION_COOLDOWN_SECONDS


ASSISTANCE_RETRY_REASON = "assistance_local_error"
ASSISTANCE_RETRY_SECONDS = 5


def log_local_error(path, phase, error):
    status = f"，HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else ""
    print(f"{path}：人工验证协助异常，阶段 {phase}，{type(error).__name__}{status}。", flush=True)


class HumanAssistance:
    def __init__(self, client, path, token, timeout=600):
        self.client, self.path, self.token, self.timeout = client, path, token, timeout
        self.used = False
        self.resolved = False
        self.outcome = None
        self.retry_reason = None
        self.handler_deadline: asyncio.Timeout | None = None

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

    async def __call__(self, browser, code, *, postal_code=None):
        page = getattr(browser, "page", None)
        if page is None or (self.used and not self.resolved):
            return False
        self.used = True
        self.resolved = False
        self.outcome = "timeout"
        deadline, seen = time.monotonic() + self.timeout, set()
        resume_pending = False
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
                try:
                    phase = "verify_host"
                    browser.verify_host("https://www.amazon.com/")
                    phase = "recheck_verification" if resume_pending else "inspect_page"
                    data = await browser.evaluate(EXTRACT)
                    if resume_pending:
                        resume_pending = False
                        delivery_matches = postal_code is None or postal_code in (data.get("delivery") or "")
                        if not data.get("blocked") and delivery_matches:
                            self.resolved = True
                            self.outcome = "resolved"
                            break
                        message = (f"页面尚未确认配送邮编 {postal_code}，请处理完成后再点击继续"
                                   if not delivery_matches else "页面仍需要验证，请处理完成后再点击继续")
                    if data.get("blocked") not in {None, "captcha", "human_verification"}:
                        self.outcome = "blocked"
                        return False
                    masks = "input[type=password],input[type=email],#nav-link-accountList"
                    if postal_code is None:
                        # Amazon's promotional countdown changes every second. It
                        # is unrelated to verification but otherwise invalidates
                        # every displayed frame before a human can click it.
                        masks += ",#navbar"
                    phase = "capture_frame"
                    payload = {"state": "waiting", "code": code, "message": message,
                               **await frame(page, masks)}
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
                        await interact(page, command)
                    await asyncio.sleep(2)
                except Exception as error:
                    log_local_error(self.path, phase, error)
                    if phase == "verify_host":
                        self.outcome = "blocked"
                        return False
                    rejected_lease = (
                        isinstance(error, httpx.HTTPStatusError)
                        and error.response.status_code in {401, 403, 404, 409}
                    )
                    can_retry = (
                        self.retry_reason is None and not rejected_lease
                        and time.monotonic() + ASSISTANCE_RETRY_SECONDS < deadline
                    )
                    if not can_retry:
                        self.outcome = "local_error"
                        return False
                    self.retry_reason = ASSISTANCE_RETRY_REASON
                    try:
                        await self.exchange(retry_notice=self.retry_reason)
                    except (httpx.HTTPError, RuntimeError) as notice_error:
                        # The result carries the notice for later delivery. Verify the lease
                        # again before publishing a new frame.
                        log_local_error(self.path, "retry_notice", notice_error)
                    await asyncio.sleep(ASSISTANCE_RETRY_SECONDS)
                    try:
                        await self.exchange()
                    except (httpx.HTTPError, RuntimeError) as lease_error:
                        log_local_error(self.path, "confirm_retry_lease", lease_error)
                        self.outcome = "local_error"
                        return False
        finally:
            if observe:
                page.remove_listener("response", capture_retry_after)
            try:
                await self.exchange({"state": "closed", "code": code})
            except (httpx.HTTPError, RuntimeError) as error:
                log_local_error(self.path, "close_frame", error)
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
