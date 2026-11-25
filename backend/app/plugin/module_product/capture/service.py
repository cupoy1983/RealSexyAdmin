"""平台采集会话业务翻译（ADR-0046 决策 14）。

传输层在 `infra` 的 `CollectorClient`，各中心 service 直接导入（决策 14a）；
本文件只做六态归一、按钮分流、采集准入与错误翻译，不存 Cookie、不启动浏览器、不落库。
网络异常一律降级为「暂时无法判断」，绝不判成登录失效（商品A36）。
"""

from typing import Any
from urllib.parse import urlsplit

import httpx

from app.core.exceptions import CustomException
from app.core.logger import logger

from .config import capture_settings
from .schema import SessionScopeSchema

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
_UNAVAILABLE = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.PoolTimeout,
    httpx.RemoteProtocolError,
)

# state(6) → (UI 五态, 中文标签, 按钮动作, 提示语)。商品A36 已拍板。
_STATE_UI: dict[str, tuple[str, str, str | None, str]] = {
    "not_logged_in": ("not_logged_in", "尚未登录", "login", "请先登录 1688"),
    "valid": ("valid", "登录有效", None, "会话有效，可以进行采集"),
    "verification_required": ("verification_required", "需要验证", "verify", "平台要求验证，请处理验证"),
    "login_required": ("login_required", "登录失效", "relogin", "登录已失效，请重新登录"),
    "unknown": ("unknown", "暂时无法判断", "retry", "网络或平台异常，稍后重试，不直接判为掉线"),
    "network_error": ("unknown", "暂时无法判断", "retry", "网络或平台异常，稍后重试，不直接判为掉线"),
}
_UNKNOWN_REASON = "network_failed"


class CaptureServiceUnavailable(Exception):
    """Collector 连不上：状态查询降级用，动作接口转成明确报错。"""


def _client() -> Any:
    """延迟导入 infra 的共享客户端：本仓还没同步它时给出可执行的提示，而不是让插件起不来。"""
    try:
        from app.plugin.infra.crawler.collector_client import CollectorClient
    except ImportError as exc:
        raise CustomException(
            msg="采集客户端未同步到本仓：请让 codex 提交并推送 infra/crawler/collector_client.py 与 product_jobs/ 后再 pull"
        ) from exc

    cfg = capture_settings()
    base = (cfg.CAPTURE_SESSION_API_BASE or "").strip().rstrip("/")
    key = (cfg.CAPTURE_SESSION_SERVICE_KEY or "").strip()
    missing = [
        name
        for name, value in (
            ("CAPTURE_SESSION_API_BASE", base),
            ("CAPTURE_SESSION_SERVICE_KEY", key),
        )
        if not value
    ]
    if missing:
        raise CustomException(msg=f"平台采集会话服务未配置，缺少：{', '.join(missing)}")
    try:
        return CollectorClient(base, key)
    except ValueError as exc:
        raise CustomException(msg=f"采集服务地址不合法：{exc}") from exc


def _http_message(exc: httpx.HTTPStatusError, action: str) -> str:
    code = exc.response.status_code
    if code in (401, 403):
        return "采集服务鉴权失败：请检查服务密钥"
    if code == 409:
        return f"{action}未执行：Collector 正在处理其他会话，请稍后再试"
    if code == 429:
        return f"{action}排队已满，请稍后再试"
    if code == 422:
        return f"{action}参数无效，请刷新后重试"
    return f"{action}失败：采集服务返回 HTTP {code}"


async def _run(action: str, call: Any) -> Any:
    """统一建连、调一个方法、把传输层异常翻译成业务异常。"""
    try:
        async with _client() as client:
            return await call(client)
    except _UNAVAILABLE as exc:
        raise CaptureServiceUnavailable(str(exc)) from exc
    except httpx.HTTPStatusError as exc:
        raise CustomException(msg=_http_message(exc, action)) from exc
    except RuntimeError as exc:  # ProductJobsClient 对 code != 0 抛 RuntimeError
        raise CustomException(msg=f"{action}被采集服务拒绝，请稍后重试") from exc
    except ValueError as exc:  # 操作标识非法、入口 origin 不可信
        raise CustomException(msg=f"{action}参数不被采集服务接受：{exc}") from exc


def _entry_url(url: str) -> str:
    """商品A41：入口必须是 HTTPS；开发环境允许回环 HTTP（与 CollectorClient 同一口径）。"""
    parsed = urlsplit(url or "")
    local_ok = parsed.scheme == "http" and parsed.hostname in _LOCAL_HOSTS
    if not parsed.hostname or parsed.username or parsed.password or not (parsed.scheme == "https" or local_ok):
        raise CustomException(msg="接管入口不是合法的 HTTPS 链接，已阻止打开；请联系运维检查 collector 网关配置")
    return url


def _degraded(scope: SessionScopeSchema, reason: str, message: str = "") -> dict[str, Any]:
    """服务不可达时只报「暂时无法判断」，绝不把网络错误写成掉线。"""
    return {
        **scope.model_dump(),
        "state": "unknown",
        "last_known_state": "unknown",
        "checked_at": None,
        "reason": reason,
        "fresh": False,
        "saved": None,
        "degraded": True,
        "message": message,
        "display": "unknown",
        "label": "暂时无法判断",
        "action": "retry",
        "hint": "网络或平台异常，稍后重试，不直接判为掉线",
        "can_capture": False,
    }


def normalize_status(raw: Any, scope: SessionScopeSchema) -> dict[str, Any]:
    """把 Collector 的六态归一成 UI 五态；未知状态一律按「暂时无法判断」处理。"""
    data = raw if isinstance(raw, dict) else {}
    state = str(data.get("state") or "unknown")
    display, label, action, hint = _STATE_UI.get(state, _STATE_UI["unknown"])
    return {
        **scope.model_dump(),
        "state": state,
        "last_known_state": data.get("last_known_state"),
        "checked_at": data.get("checked_at"),
        "reason": data.get("reason"),
        "fresh": data.get("fresh"),
        "saved": data.get("saved"),
        "degraded": False,
        "display": display,
        "label": label,
        "action": action,
        "hint": hint,
        "can_capture": state == "valid",
        "message": "",
    }


async def capabilities() -> dict[str, Any]:
    cfg = capture_settings()
    session_name = (cfg.CAPTURE_SESSION_NAME or "default").strip() or "default"
    try:
        raw = await _run("读取采集能力", lambda client: client.capabilities())
    except (CaptureServiceUnavailable, CustomException) as exc:
        logger.warning("采集能力读取失败，按不可用返回：{}", exc)
        return {"platforms": [], "session_name": session_name, "degraded": True, "message": str(exc)}
    data = raw if isinstance(raw, dict) else {}
    return {**data, "session_name": session_name, "degraded": False, "message": ""}


async def status(scope: SessionScopeSchema) -> dict[str, Any]:
    try:
        raw = await _run("读取会话状态", lambda client: client.session_status(scope.platform, scope.session_name))
    except CaptureServiceUnavailable as exc:
        logger.warning("采集会话状态查询失败，降级为暂时无法判断：{}", exc)
        return _degraded(scope, _UNKNOWN_REASON)
    except CustomException as exc:
        logger.warning("采集会话状态查询配置异常，降级为暂时无法判断：{}", exc)
        return _degraded(scope, "client_unavailable", str(exc))
    return normalize_status(raw, scope)


async def check(scope: SessionScopeSchema, *, force: bool) -> Any:
    return await _run(
        "会话检查",
        lambda client: client.check_session(scope.platform, scope.session_name, force=force),
    )


async def access(scope: SessionScopeSchema) -> Any:
    return await _run(
        "登录入口申请",
        lambda client: client.login_access(scope.platform, scope.session_name),
    )


async def operation(operation_id: str) -> Any:
    return await _run("操作进度查询", lambda client: client.session_operation(operation_id))


async def entry(operation_id: str) -> Any:
    data = await _run("接管入口领取", lambda client: client.login_entry(operation_id))
    if isinstance(data, dict) and data.get("url"):
        data["url"] = _entry_url(str(data["url"]))
    return data
