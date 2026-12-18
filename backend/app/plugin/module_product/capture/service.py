"""平台采集会话业务翻译（ADR-0046 决策 14）。

传输层在 `infra` 的 `CollectorClient`，各中心 service 直接导入（决策 14a）；
本文件只做六态归一、按钮分流、采集准入与错误翻译，不存 Cookie、不启动浏览器、不落库。
网络异常一律降级为「暂时无法判断」，绝不判成登录失效（商品A36）。
"""

import hashlib
import re
import time
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from app.core.exceptions import CustomException
from app.core.logger import logger

from .config import capture_settings
from .schema import SessionScopeSchema

# 会话名规则与 collector 侧一致：中文、ASCII 字母数字、下划线、连字符，1–48 位。
_SESSION_NAME_RE = re.compile(r"[a-zA-Z0-9_\u3400-\u4dbf\u4e00-\u9fff-]{1,48}")
_DEFAULT_SESSION_NAME = "default-1688"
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
    # 采集任务回报「访问被拒」（HTTP 403）：平台侧拒绝不等于登录失效（ADR-0046 决策 14d），
    # 按「需要验证」处理，让用户去 noVNC 里处理，别误判成掉线。
    "access_denied": ("verification_required", "需要验证", "verify", "平台拒绝了当前访问，请处理验证后再采集"),
}
_UNKNOWN_REASON = "network_failed"

# 诊断类原因码给具体提示，别一律说成「网络或平台异常」（2026-11-26 实测 browser_start_failed）。
_REASON_HINT: dict[str, str] = {
    "browser_start_failed": "collector 上的浏览器启动失败（登录态已保存），请让运维检查登录窗口或显示服务后重试",
    "unrecognized_page": "页面识别不出登录标志，请在 noVNC 里展开账号菜单让「退出登录」可见后再点「校验并保存」",
    "check_failed": "检查过程失败，请稍后重试",
    "window_busy": "collector 正在处理其他会话，请稍后再试",
}


class CaptureServiceUnavailable(Exception):
    """Collector 连不上：状态查询降级用，动作接口转成明确报错。"""


def _client(credentials_file: str = "") -> Any:
    """按凭据文件建客户端；`CollectorClient.from_file` 读私有 JSON，密钥不进前端与日志。"""
    try:
        from app.plugin.infra.crawler.collector_client import CollectorClient
    except ImportError as exc:  # infra 未同步时的兜底提示，不让插件起不来
        raise CustomException(
            msg="采集客户端未同步到本仓：请先合并 infra/crawler 的采集接口提交"
        ) from exc

    cfg = capture_settings()
    path = credentials_file.strip() or (cfg.CAPTURE_SESSION_CREDENTIALS_FILE or "").strip()
    if not path:
        raise CustomException(msg="平台采集会话服务未配置，缺少：CAPTURE_SESSION_CREDENTIALS_FILE")
    try:
        return CollectorClient.from_file(path)
    except FileNotFoundError as exc:
        raise CustomException(msg=f"采集服务凭据文件不存在：{path}") from exc
    except KeyError as exc:
        raise CustomException(msg="采集服务凭据文件缺少 api_url 或 api_key") from exc
    except ValueError as exc:  # 符号链接、地址非 HTTPS／回环、JSON 解析失败
        raise CustomException(msg=f"采集服务凭据不可用：{exc}") from exc


def _http_message(exc: httpx.HTTPStatusError, action: str) -> str:
    code = exc.response.status_code
    if code in (401, 403):
        return "采集服务鉴权失败：请检查服务密钥"
    if code == 409:
        try:
            if exc.response.json().get("msg") == "claim_already_exists":
                return "同一商品和店铺已有本机批次，请刷新队列查看"
        except (ValueError, AttributeError):
            pass
        return f"{action}未执行：collector 正忙，或该请求已提交过且内容不同，请稍后再试"
    if code == 429:
        return f"{action}排队已满，请稍后再试"
    if code == 422:
        return f"{action}参数无效，请刷新后重试"
    return f"{action}失败：采集服务返回 HTTP {code}"


async def _run(action: str, call: Any, *, credentials_file: str = "") -> Any:
    """统一建连、调一个方法、把传输层异常翻译成业务异常。"""
    try:
        async with (_client(credentials_file) if credentials_file else _client()) as client:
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


_OFFER_RE = re.compile(r"^https?://(?:detail|m)\.1688\.com/offer/([1-9][0-9]{0,19})\.html(?:[?#].*)?$", re.I)


def canonical_offer_url(raw: str) -> str:
    """只接受 1688 商品详情链接，统一成 collector 认的 https://detail.1688.com/offer/<id>.html。"""
    match = _OFFER_RE.match((raw or "").strip())
    if not match:
        raise CustomException(msg="只接受 1688 商品详情链接（形如 https://detail.1688.com/offer/123456.html）")
    return f"https://detail.1688.com/offer/{match.group(1)}.html"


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
    reason = str(data.get("reason") or "")
    if reason in _REASON_HINT and display == "unknown":
        hint = _REASON_HINT[reason]
    return {
        **scope.model_dump(),
        "state": state,
        "last_known_state": data.get("last_known_state"),
        "checked_at": data.get("checked_at"),
        "reason": data.get("reason"),
        "fresh": data.get("fresh"),
        "saved": data.get("saved"),
        # Collector 新版会话健康记录会带这个标志：已知异常时不因 fresh=false 重开浏览器，
        # 本域只透传给前端展示，不据此改写状态。
        "requires_attention": data.get("requires_attention"),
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
    session_name = (cfg.CAPTURE_SESSION_NAME or "").strip() or _DEFAULT_SESSION_NAME
    if not _SESSION_NAME_RE.fullmatch(session_name):
        logger.warning("CAPTURE_SESSION_NAME 含非法字符，回退默认值：{}", _DEFAULT_SESSION_NAME)
        session_name = _DEFAULT_SESSION_NAME
    try:
        raw = await _run("读取采集能力", lambda client: client.capabilities())
    except (CaptureServiceUnavailable, CustomException) as exc:
        logger.warning("采集能力读取失败，按不可用返回：{}", exc)
        return {"platforms": [], "session_name": session_name, "degraded": True, "message": str(exc)}
    data = raw if isinstance(raw, dict) else {}
    return {**data, "session_name": session_name, "degraded": False, "message": ""}


async def status(scope: SessionScopeSchema, *, credentials_file: str = "") -> dict[str, Any]:
    try:
        kwargs = {"credentials_file": credentials_file} if credentials_file else {}
        raw = await _run("读取会话状态", lambda client: client.session_status(scope.platform, scope.session_name), **kwargs)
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


async def access(scope: SessionScopeSchema, *, credentials_file: str = "") -> Any:
    return await _run(
        "登录入口申请",
        lambda client: client.login_access(scope.platform, scope.session_name),
        credentials_file=credentials_file,
    )


async def operation(operation_id: str, *, credentials_file: str = "") -> Any:
    return await _run("操作进度查询", lambda client: client.session_operation(operation_id),
                      credentials_file=credentials_file)


async def entry(operation_id: str, *, credentials_file: str = "") -> Any:
    data = await _run("接管入口领取", lambda client: client.login_entry(operation_id),
                      credentials_file=credentials_file)
    if isinstance(data, dict) and data.get("url"):
        data["url"] = _entry_url(str(data["url"]))
    return data


# ---------------------------------------------------------------------------
# 采集任务（C1：单条下发 + 轮询 + 取结果；结果入库发布快麦留下一轮）
# ---------------------------------------------------------------------------


async def submit_job(url: str, session_name: str, *, refresh: bool = False, reuse_current: bool = False,
                     request_id: UUID | None = None) -> Any:
    """提交一条 1688 采集任务。

    同一会话名 + 同一链接默认复用同一个幂等键，重复点不会重复采集（返回上次结果）；
    `refresh=True` 时换上带时间戳的幂等键，让 collector 重新访问 1688。
    """
    canonical = canonical_offer_url(url)
    seed = f"{session_name}:{canonical}"
    if refresh:
        seed = f"{seed}:{request_id or time.time_ns()}"
    key = hashlib.sha256(seed.encode()).hexdigest()[:32]
    payload = dict(platform="1688", url=canonical, session_name=session_name, idempotency_key=key)

    async def start(client):
        if not reuse_current or refresh:
            return await client.submit(**payload)
        try:
            return await client.submit(**payload, reuse_current=True)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404 or _error_reason(exc) != "not_found":
                raise
        # Collector 尚未升级时保留原流程。只有明确没有已保存结果才提交。
        saved = await current_product("1688", canonical)
        if not saved["supported"]:
            raise CustomException(msg=saved["message"])
        if saved["available"]:
            return {**saved["job"], "result": saved["result"], "replayed": True}
        return await client.submit(**payload)

    return await _run("提交采集任务", start)


async def job_status(job_id: str, *, include_result: bool = False) -> Any:
    return await _run("查询采集任务", lambda client: client.status(job_id, include_result=True) if include_result else client.status(job_id))


async def job_result(job_id: str) -> Any:
    return await _run("获取采集结果", lambda client: client.result(job_id))


# ---------------------------------------------------------------------------
# 当前商品结果（handoff 第 1／2 条：普通读取优先复用，不创建任务）
# ---------------------------------------------------------------------------


def _error_reason(exc: httpx.HTTPStatusError) -> str:
    """取 collector 错误响应里的 msg/reason，用于区分「没有结果」和「版本不支持」。"""
    try:
        body = exc.response.json()
    except Exception:
        return ""
    if isinstance(body, dict):
        return str(body.get("msg") or body.get("reason") or "")
    return ""


_NOT_SUPPORTED = {
    "available": False,
    "supported": False,
    "job": None,
    "result": None,
    "message": "采集服务版本不满足：不支持查询当前商品结果，请先升级 Collector 后再试",
}


async def current_product(platform: str, url: str) -> dict[str, Any]:
    """按平台 + 商品链接读已有成功结果，不创建任务、不访问平台。

    - 有结果：`available=True`，带 job（含实际执行会话）与 result
    - 没有结果：collector 返回 404 `product_not_found` → `available=False, supported=True`
    - 版本不支持（旧版没有该路由，404 但不是 product_not_found，或 405）→ `supported=False`
    - 网络／鉴权异常：照常抛错，**不能被当成「没有结果」而自动新建采集**
    """
    canonical = canonical_offer_url(url)
    try:
        async with _client() as client:
            data = await client.current_product(platform=platform, url=canonical)
    except _UNAVAILABLE as exc:
        raise CaptureServiceUnavailable(str(exc)) from exc
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 404:
            if _error_reason(exc) == "product_not_found":
                return {"available": False, "supported": True, "job": None, "result": None}
            return dict(_NOT_SUPPORTED)
        if status == 405:
            return dict(_NOT_SUPPORTED)
        raise CustomException(msg=_http_message(exc, "查询当前商品结果")) from exc
    except ValueError as exc:
        raise CustomException(msg=f"查询当前商品结果参数不被采集服务接受：{exc}") from exc
    payload = data if isinstance(data, dict) else {}
    return {
        "available": payload.get("result") is not None,
        "supported": True,
        "job": payload.get("job"),
        "result": payload.get("result"),
    }
