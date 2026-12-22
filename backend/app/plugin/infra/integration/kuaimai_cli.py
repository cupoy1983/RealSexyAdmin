"""快麦 CLI 传输适配：固定能力白名单，不经过 shell，不回显凭据或原始输出。"""

import asyncio
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from time import perf_counter
from typing import Any

from app.core.exceptions import CustomException
from app.core.logger import logger

from .cli_config import cli_settings

FETCH = "platform.purchase.batchGetProductFromPlatform.Y1238-174755"
PAGE = "platform.purchase.page.Y1238-174763"
SAVE = "platform.purchase.batchSaveOrUpdate.Y1238-174759"
BIND = "platform.purchase.bindProduct.Y1238-174767"
RELEASE = "platform.purchase.releaseProduct.Y1238-174771"
_ALLOWED = {FETCH, PAGE, SAVE, BIND, RELEASE}


class CliFailure(CustomException):
    """为写请求保留可关联的错误摘要，禁止透传原始响应。"""

    def __init__(self, message: str, stage: str, details: dict | None = None, *, returncode: int | None = None):
        super().__init__(msg=message)
        details = details or {}
        code = str(next((details[key] for key in ("code", "errorCode", "result")
                         if details.get(key) is not None), ""))
        trace = str(details.get("traceId") or details.get("trace_id") or details.get("requestId") or "")
        status = str(details.get("httpStatus") or details.get("statusCode") or details.get("status") or "")
        upstream_message = str(details.get("message") or details.get("msg") or "")
        reason = next((label for keywords, label in (
            (("权限", "无权", "forbidden", "permission denied"), "权限不足"),
            (("未登录", "授权失效", "unauthorized"), "授权失败"),
            (("参数", "必填", "invalid parameter"), "参数校验失败"),
            (("库存", "缺货"), "库存校验失败"),
            (("已生成", "重复"), "已有采购或重复请求"),
            (("仓库", "供应商"), "仓库或供应商校验失败"),
        ) if any(keyword in upstream_message.lower() for keyword in keywords)), message)
        self.diagnostic = {
            "stage": stage,
            "reason": reason,
            "upstream_code": code if re.fullmatch(r"(?:-?[0-9]{1,9}|[A-Za-z][A-Za-z0-9_]{1,39})", code) else None,
            "http_status": int(status) if re.fullmatch(r"[1-5][0-9]{2}", status) else None,
            "trace_id": trace if re.fullmatch(r"(?:[0-9]{16,24}|[a-fA-F0-9]{32}|[a-fA-F0-9-]{36})", trace) else None,
            "cli_exit_code": returncode,
        }


def executable() -> str:
    configured = os.environ.get("KUAIMAI_CLI", "")
    found = configured or shutil.which("kuaimai-cli") or ""
    if not found:
        raise CustomException(msg="服务端未安装快麦 CLI，请安装后配置 KUAIMAI_CLI")
    path = Path(found)
    if path.suffix.lower() in {".cmd", ".bat", ".ps1"} or (os.name == "nt" and not path.suffix):
        # npm 安装器的包装脚本最终调用此原生程序；直接运行避免 cmd 解释请求内容。
        native = path.parent / "node_modules" / "@kuaimai-cli" / "cli" / "bin" / "kuaimai-cli.exe"
        if not native.is_file():
            raise CustomException(msg="请将 KUAIMAI_CLI 配置为快麦 CLI 原生可执行文件")
        path = native
    if not path.is_file():
        raise CustomException(msg="KUAIMAI_CLI 指向的程序不存在")
    return str(path)


async def _run(args: list[str], *, writing: bool = False) -> dict[str, Any]:
    started = perf_counter()
    data = {}
    stage = args[2] if args[:2] == ["web", "call"] else ":".join(args[:2])
    try:
        data = await _run_process(args, writing=writing)
        return data
    finally:
        upstream = data.get("qTime") if isinstance(data, dict) else None
        logger.info("快麦CLI耗时 api={} total_ms={} upstream_ms={}", stage,
                    round((perf_counter() - started) * 1000), upstream)


async def _run_process(args: list[str], *, writing: bool = False) -> dict[str, Any]:
    try:
        cli_path = executable()
    except CustomException as exc:
        raise CliFailure(exc.msg, "executable_unavailable") from exc
    command = [cli_path, *args, "--output", "json"]
    maintenance = cli_settings()
    child_env = {
        **os.environ,
        "KUAIMAI_CLI_SKIP_SKILL_SYNC": "0" if maintenance.CLI_SKILL_SYNC_ENABLED else "1",
        "KUAIMAI_CLI_SKIP_UPDATE_CHECK": "0" if maintenance.CLI_UPDATE_CHECK_ENABLED else "1",
    }
    try:
        result = await asyncio.to_thread(
            subprocess.run, command, capture_output=True, timeout=75, check=False,
            # 仅对子进程生效，不影响用户终端；Registry 与正常授权流程保持原有行为。
            env=child_env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired as exc:
        suffix = "结果未知，请刷新映射核对后再操作，勿直接重试" if writing else "请稍后重新查询"
        raise CliFailure(f"快麦 CLI 请求超时，{suffix}", "subprocess_timeout") from exc
    except OSError as exc:
        raise CliFailure("快麦 CLI 启动失败，请检查服务端程序与权限", "subprocess_start") from exc
    try:
        envelope = json.loads(result.stdout.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        if writing and not result.stdout and result.returncode:
            stderr = result.stderr.decode("utf-8", "replace")
            if any(line.startswith('业务域 "') and '未配置 URL；请执行: kuaimai-cli config set' in line
                   for line in stderr.splitlines()):
                raise CliFailure("快麦 CLI 业务域未配置 URL，请先配置对应业务域", "domain_unconfigured",
                                 returncode=result.returncode) from exc
        raise CliFailure("快麦 CLI 输出格式异常，请检查服务端 CLI 版本", "invalid_output",
                         returncode=result.returncode) from exc
    if not isinstance(envelope, dict) or result.returncode or envelope.get("ok") is not True:
        response = envelope if isinstance(envelope, dict) else {}
        details = {k: response[k] for k in ("traceId", "trace_id", "requestId", "httpStatus") if k in response}
        for field in ("meta", "error"):
            if isinstance(response.get(field), dict):
                details.update(response[field])
        code = str(details.get("code", "")).upper()
        message, stage = "快麦 CLI 调用失败，请检查服务端系统授权、采购域地址与接口权限", "cli_failure"
        if code in {"TOKEN_EXPIRED", "ACCESS_TOKEN_EXPIRED", "INVALID_ACCESS_TOKEN", "AUTH_EXPIRED", "NOT_LOGGED_IN"}:
            message, stage = "快麦 CLI 授权失效，请检查系统账号有效期", "cli_auth"
        elif any(part in code for part in ("TIMEOUT", "NETWORK", "CONNECTION")):
            message, stage = "快麦 CLI 网络请求失败，写入结果需回查。", "cli_network"
        raise CliFailure(message, stage, details, returncode=result.returncode)
    return envelope.get("data") or {}


async def status() -> dict[str, bool]:
    data = await _run(["auth", "status"])
    return {"system_logged_in": bool(data.get("system", {}).get("logged_in"))}


async def order_domain_configured() -> bool:
    from urllib.parse import urlsplit

    key = "domains.订单.url"
    try:
        data = await _run(["config", "get", key])
        url = urlsplit(str(data.get(key) or "").strip())
        return url.scheme in {"http", "https"} and bool(url.hostname)
    except (CustomException, ValueError, AttributeError):
        return False


async def call(api_id: str, body: dict | list) -> dict[str, Any]:
    for attempt in range(3):
        try:
            return await _call_once(api_id, body)
        except CustomException as exc:
            if api_id in {SAVE, BIND, RELEASE} or attempt == 2 or not network_error(exc):
                raise
            await asyncio.sleep(0.3 * (2**attempt))


def network_error(exc: Exception) -> bool:
    return isinstance(exc, CustomException) and ("网络" in exc.msg or "超时" in exc.msg)


async def _call_once(api_id: str, body: dict | list) -> dict[str, Any]:
    if api_id not in _ALLOWED:
        raise ValueError("未允许的快麦 CLI 能力")
    # bindProduct 在 registry 中误标为 read，按实际副作用识别写操作。
    data = await _run(
        ["web", "call", api_id, "--body", json.dumps(body, ensure_ascii=True)],
        writing=api_id in {SAVE, BIND, RELEASE},
    )
    # 采购侧真实响应允许省略 suc；必须 result=1，若显式带 suc 则仍须为 true。
    if not isinstance(data, dict) or data.get("result") != 1 or ("suc" in data and data["suc"] is not True):
        if isinstance(data, dict) and any(word in str(data.get("message", "")) for word in ("权限受限", "未购买", "未开通")):
            raise CustomException(msg="快麦 1688 商品采集权限受限，请先购买并开通快麦对应的 1688 采集／映射服务，再处理映射")
        raise CustomException(msg="快麦业务请求失败，请检查系统授权与采购账号状态")
    business = data.get("data")
    if not isinstance(business, dict) or ("code" in business and business["code"] != "success"):
        raise CustomException(msg="快麦未确认业务操作成功，请刷新后核对")
    return business
