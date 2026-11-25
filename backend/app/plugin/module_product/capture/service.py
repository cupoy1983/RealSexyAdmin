"""平台采集会话同源代理（ADR-0046 决策 14／设计文档 7.4）。

只转发 collector 上会话服务的六个接口：不保存 1688 Cookie、不启动浏览器、不落库。
网络异常一律降级为「暂时无法判断」，绝不判成登录失效（商品A36）。
六个代码状态收敛成五个 UI 状态，按钮分流与文案收在后端，前端只渲染。
"""

from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from app.core.exceptions import CustomException
from app.core.logger import logger

from .config import capture_settings
from .schema import SessionScopeSchema

_TIMEOUT = httpx.Timeout(connect=5.0, read=15.0, write=10.0, pool=5.0)
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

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
    """会话服务连不上／响应不可解析：状态查询降级用，动作接口转成明确报错。"""


def _base() -> tuple[str, str]:
    """校验配置，只报缺哪个键、绝不回显令牌值。生产必须 HTTPS，dev 允许回环 HTTP。"""
    cfg = capture_settings()
    missing = [
        name
        for name, value in (
            ("CAPTURE_SESSION_API_BASE", cfg.CAPTURE_SESSION_API_BASE),
            ("CAPTURE_SESSION_TOKEN", cfg.CAPTURE_SESSION_TOKEN),
        )
        if not (value or "").strip()
    ]
    if missing:
        raise CustomException(msg=f"平台采集会话服务未配置，缺少：{', '.join(missing)}")
    base = cfg.CAPTURE_SESSION_API_BASE.strip().rstrip("/")
    parsed = urlsplit(base)
    local_ok = parsed.scheme == "http" and parsed.hostname in _LOCAL_HOSTS
    if not parsed.netloc or not (parsed.scheme == "https" or local_ok):
        raise CustomException(msg="平台采集会话服务地址必须是 HTTPS（开发可用本机回环 HTTP）")
    return base, cfg.CAPTURE_SESSION_TOKEN.strip()


def _https_entry(url: str) -> str:
    """商品A41：接管入口必须是生产可达的 HTTPS 链接，且不能带用户名密码。"""
    parsed = urlsplit(url or "")
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise CustomException(msg="接管入口不是合法的 HTTPS 链接，已阻止打开；请联系运维检查 collector 网关配置")
    return url


async def _request(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
) -> Any:
    base, token = _base()
    url = f"{base}{path}"
    # trust_env=False：不读本机 HTTP(S)_PROXY，避免沙箱代理把请求引到无关端口。
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False) as client:
            resp = await client.request(
                method, url, params=params, json=payload,
                headers={"Authorization": f"Bearer {token}"},
            )
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout,
            httpx.WriteTimeout, httpx.PoolTimeout, httpx.RemoteProtocolError) as exc:
        raise CaptureServiceUnavailable(str(exc)) from exc
    try:
        body = resp.json()
    except ValueError as exc:
        raise CaptureServiceUnavailable(f"HTTP {resp.status_code} 非 JSON 响应") from exc
    if not isinstance(body, dict):
        raise CaptureServiceUnavailable("会话服务响应格式异常")
    if resp.status_code >= 400 or body.get("code") not in (0, None):
        raise CustomException(msg=f"平台采集会话服务返回异常：{body.get('msg') or resp.status_code}")
    return body.get("data")


def _degraded(scope: SessionScopeSchema, reason: str) -> dict[str, Any]:
    """服务不可达时只报「暂时无法判断」，绝不把网络错误写成掉线。"""
    return {
        **scope.model_dump(),
        "state": "unknown",
        "last_known_state": "unknown",
        "checked_at": None,
        "reason": reason,
        "fresh": False,
        "online": False,
        "generation": 0,
        "pending_operation": None,
        "degraded": True,
        "display": "unknown",
        "label": "暂时无法判断",
        "action": "retry",
        "hint": "网络或平台异常，稍后重试，不直接判为掉线",
        "can_capture": False,
    }


def normalize_status(raw: Any, scope: SessionScopeSchema) -> dict[str, Any]:
    """把 collector 的六态归一成 UI 五态；未知状态一律按「暂时无法判断」处理。"""
    data = raw if isinstance(raw, dict) else {}
    state = str(data.get("state") or "unknown")
    display, label, action, hint = _STATE_UI.get(state, _STATE_UI["unknown"])
    online = bool(data.get("online", False))  # 缺 online 一律按不在线，不放行采集
    return {
        **scope.model_dump(),
        **{k: data.get(k) for k in (
            "checked_at", "reason", "fresh", "online", "generation", "pending_operation", "last_known_state",
        )},
        "state": state,
        "degraded": False,
        "display": display,
        "label": label,
        "action": action,
        "hint": hint,
        "can_capture": state == "valid" and online,
    }


async def capabilities() -> Any:
    try:
        return await _request("GET", "/capabilities")
    except CaptureServiceUnavailable as exc:
        logger.warning("平台采集会话服务不可用，capabilities 返回空：{}", exc)
        return {"collectors": [], "cache_seconds": 60, "protocol_version": 1, "degraded": True}


async def status(scope: SessionScopeSchema) -> dict[str, Any]:
    try:
        raw = await _request("GET", "", params=scope.model_dump())
    except CaptureServiceUnavailable as exc:
        logger.warning("平台采集会话状态查询失败，降级为暂时无法判断：{}", exc)
        return _degraded(scope, _UNKNOWN_REASON)
    return normalize_status(raw, scope)


async def check(scope: SessionScopeSchema, *, force: bool) -> Any:
    payload = {**scope.model_dump(), "force": force}
    try:
        return await _request("POST", "/check", payload=payload)
    except CaptureServiceUnavailable as exc:
        raise CustomException(msg=f"会话检查请求失败，请稍后重试：{exc}") from exc


async def access(scope: SessionScopeSchema) -> Any:
    try:
        return await _request("POST", "/access", payload=scope.model_dump())
    except CaptureServiceUnavailable as exc:
        raise CustomException(msg=f"登录入口申请失败，请稍后重试：{exc}") from exc


async def operation(operation_id: str) -> Any:
    try:
        return await _request("GET", f"/operation/{quote(operation_id, safe='')}")
    except CaptureServiceUnavailable as exc:
        raise CustomException(msg=f"操作进度查询失败，请稍后重试：{exc}") from exc


async def entry(operation_id: str) -> Any:
    try:
        data = await _request("POST", f"/operation/{quote(operation_id, safe='')}/entry")
    except CaptureServiceUnavailable as exc:
        raise CustomException(msg=f"接管入口领取失败，请重新申请登录：{exc}") from exc
    if isinstance(data, dict) and isinstance(data.get("secret"), dict):
        secret = data["secret"]
        if secret.get("url"):
            secret["url"] = _https_entry(str(secret["url"]))
    return data
