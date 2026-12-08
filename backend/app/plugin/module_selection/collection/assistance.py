"""只在真人明确操作时处理验证，持续使用当前页面及有效批次。"""

import asyncio
import contextlib
import time

import httpx

from app.plugin.infra.crawler.interactive import frame, interact


class HumanAssistance:
    def __init__(self, client, path, token, timeout=600):
        self.client, self.path, self.token, self.timeout = client, path, token, timeout
        self.used = False
        self.resolved = False
        self.outcome = None

    async def exchange(self, payload):
        response = await self.client.post(self.path + "/heartbeat", json={"token": self.token, "secret": payload})
        response.raise_for_status()
        body = response.json()
        if body.get("code") != 0:
            raise RuntimeError("后台拒绝人工接管续约")
        return (body.get("data") or {}).get("secret")

    async def __call__(self, browser, code, *, postal_code=None):
        page = getattr(browser, "page", None)
        if self.used or page is None:
            return False
        self.used = True
        self.outcome = "timeout"
        deadline, seen = time.monotonic() + self.timeout, set()
        message = (f"请在当前页面确认美国配送邮编 {postal_code}，然后点击继续采集"
                   if postal_code else "请在当前页面完成人工验证，然后点击继续采集")
        from .service import EXTRACT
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
                            return True
                        message = (f"页面尚未确认配送邮编 {postal_code}，请处理完成后再点击继续"
                                   if not delivery_matches else "页面仍需要验证，请处理完成后再点击继续")
                    else:
                        await interact(page, command)
                await asyncio.sleep(2)
        except Exception:
            self.outcome = "local_error"
            return False
        finally:
            with contextlib.suppress(httpx.HTTPError, RuntimeError):
                await self.exchange({"state": "closed", "code": code})
        return False
