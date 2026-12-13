"""Let the management service call the existing Collector login API."""

import json
import os
from typing import get_args

import httpx

from app.core.exceptions import CustomException
from app.plugin.infra.crawler.collector_client import CollectorClient

from .model import SessionState


OPERATION_SECONDS = 600
STATES = frozenset(get_args(SessionState))


def configured_collectors():
    try:
        data = json.loads(os.environ.get("SELECTION_SESSION_DIRECT_COLLECTORS", "{}"))
        if not isinstance(data, dict):
            raise ValueError()
        for item in data.values():
            if (
                not isinstance(item, dict) or not isinstance(item.get("credentials_file"), str)
                or not item["credentials_file"] or not isinstance(item.get("platforms"), list)
                or not item["platforms"] or not all(isinstance(name, str) for name in item["platforms"])
            ):
                raise ValueError()
        return data
    except ValueError:
        raise CustomException(msg="平台会话执行端配置无效", status_code=503) from None


class DirectSessions:
    def __init__(self, auth, redis):
        self.user_id = auth.user.id
        self.redis = redis
        self.collectors = configured_collectors()

    def supports(self, collector_id):
        return collector_id in self.collectors

    @staticmethod
    def key(identifier):
        return "selection:direct-session:operation:" + identifier

    async def call(self, collector_id, method, *args, **kwargs):
        settings = self.collectors.get(collector_id)
        if not settings:
            raise CustomException(msg="执行端已停用或配置已变化", status_code=409)
        try:
            async with CollectorClient.from_file(settings["credentials_file"]) as client:
                return await getattr(client, method)(*args, **kwargs)
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if status in {404, 409, 422, 429}:
                messages = {
                    404: "Collector 上的会话操作不存在或已过期",
                    409: "Collector 的人工窗口正忙或入口已失效",
                    422: "Collector 不支持指定平台或会话名",
                    429: "Collector 的会话操作队列已满",
                }
                raise CustomException(msg=messages[status], status_code=status) from None
            raise CustomException(msg="Collector 会话服务暂时不可用", status_code=503) from None
        except (httpx.HTTPError, OSError, ValueError, KeyError, RuntimeError):
            raise CustomException(msg="Collector 会话服务暂时不可用", status_code=503) from None

    def validate_scope(self, scope):
        if scope.platform not in self.collectors[scope.collector_id]["platforms"]:
            raise CustomException(msg="执行端未声明支持该平台", status_code=422)

    async def status(self, scope):
        self.validate_scope(scope)
        data = await self.call(scope.collector_id, "session_status", scope.platform, scope.account)
        state = data.get("state", "unknown")
        state = state if state in STATES else "unknown"
        return {
            **scope.model_dump(),
            "state": state,
            "last_known_state": state,
            "reason": data.get("reason", "not_checked"),
            "checked_at": data.get("checked_at"),
            "fresh": bool(data.get("fresh")),
            "online": True,
            "generation": 0,
            "pending_operation": None,
        }

    async def request(self, scope, kind, *, force=False):
        self.validate_scope(scope)
        if kind == "check":
            result = await self.call(scope.collector_id, "check_session", scope.platform, scope.account, force=force)
        else:
            result = await self.call(scope.collector_id, "login_access", scope.platform, scope.account)
        identifier = result.get("operation_id")
        if identifier is not None:
            identifier = CollectorClient.operation_id(identifier)
            mapping = {"user_id": self.user_id, "collector_id": scope.collector_id, "platform": scope.platform,
                       "account": scope.account, "kind": kind}
            if not await self.redis.set(self.key(identifier), json.dumps(mapping), ex=OPERATION_SECONDS, nx=True):
                raise CustomException(msg="Collector 返回了重复的会话操作标识", status_code=409)
        return {"operation_id": identifier, "cached": bool(result.get("cached"))}

    async def operation(self, identifier, *, claim_entry, browser_origin):
        raw = await self.redis.get(self.key(identifier))
        if not raw:
            return None
        record = json.loads(raw)
        if record.pop("user_id") != self.user_id:
            raise CustomException(msg="会话操作不存在或已过期", status_code=404)
        collector_id = record["collector_id"]
        remote = await self.call(collector_id, "session_operation", identifier)
        state = {"running": "leased", "completed": "completed"}.get(remote.get("state"), "expired")
        response = {**record, "operation_id": identifier, "state": state}
        if remote.get("reason"):
            response["reason"] = remote["reason"]
        if isinstance(remote.get("result"), dict):
            response["result_state"] = remote["result"].get("state", "unknown")
            response["reason"] = remote["result"].get("reason", "not_checked")
        if claim_entry:
            if record["kind"] != "access" or state != "completed":
                raise CustomException(msg="人工登录入口尚未就绪", status_code=409)
            entry = await self.call(collector_id, "login_entry", identifier, browser_origin=browser_origin(collector_id))
            response["secret"] = {"url": entry["url"]}
        return response
