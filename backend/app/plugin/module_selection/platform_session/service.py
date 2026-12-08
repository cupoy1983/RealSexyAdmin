import json
import os
from urllib.parse import urlsplit

from app.core.exceptions import CustomException
from app.plugin.infra.crawler.session_broker import SessionConflict

from .crud import PlatformSessionCRUD


def browser_origin(collector):
    try:
        origin = json.loads(os.environ.get("SELECTION_SESSION_BROWSER_ORIGINS", "{}"))[collector]
        url = urlsplit(origin)
        if url.scheme != "https" and not (url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost", "::1"}):
            raise ValueError()
        if not url.hostname or url.username or url.password or url.path not in {"", "/"} or url.query or url.fragment:
            raise ValueError()
        return origin.rstrip("/")
    except (KeyError, ValueError, TypeError):
        raise CustomException(msg="执行端未配置可达的受保护浏览器入口", status_code=409) from None


class PlatformSessionService:
    def __init__(self, auth, redis):
        self.auth, self.crud = auth, PlatformSessionCRUD(redis)

    async def call(self, method, *args, **kwargs):
        try:
            return await getattr(self.crud, method)(*args, **kwargs)
        except SessionConflict as error:
            raise CustomException(msg=str(error), status_code=409) from None

    async def status(self, scope):
        return await self.call("status", scope.collector_id, scope.platform, scope.account)

    async def request(self, scope, kind, *, force=False):
        if kind == "access":
            browser_origin(scope.collector_id)
        return await self.call("enqueue", scope.collector_id, scope.platform, scope.account, kind, self.auth.user.id, force=force)

    async def operation(self, operation_id, *, claim_entry=False):
        result = await self.call("operation", operation_id, self.auth.user.id, claim_entry=claim_entry)
        if result.get("secret"):
            result["secret"] = {"url": browser_origin(result["collector_id"]) + "/entry#access=" + result["secret"]}
        return result
