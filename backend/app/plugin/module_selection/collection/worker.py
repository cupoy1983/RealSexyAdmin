"""独立执行端：领取、采集、本地留存和幂等补传。"""

import argparse
import asyncio
import contextlib
import logging
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from app.plugin.infra.crawler.session import GuestSessionStore
from app.plugin.infra.crawler.traffic import TrafficGate

from .assistance import HumanAssistance
from .browser import EdgeBrowser
from .credentials import CollectorClient
from .diagnostics import CURRENT_DIAGNOSTICS, DiagnosticRecorder, capture_failure
from .runtime import (
    CURRENT_ASSISTANCE,
    CURRENT_GATE,
    CURRENT_SESSION,
    NAVIGATION_COOLDOWN_SECONDS,
    cooldown_result,
)
from .schema import RETRY_REASON_PATTERN, CollectionIssue, CollectionRequest, CollectionResult
from .service import collect
from .spool import Spool, single_instance


def save_result(directory: Path, result: CollectionResult, name: str | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (name or f"{uuid4().hex}.json")
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


async def api(client: httpx.AsyncClient, path: str, data: dict | None = None):
    response = await client.post(path, json=data)
    response.raise_for_status()
    body = response.json()
    if body.get("code") != 0:
        raise RuntimeError("管理后台拒绝请求，请检查账号权限与任务状态")
    return body.get("data")


async def heartbeat(client: httpx.AsyncClient, path: str, token: str) -> None:
    while True:
        await asyncio.sleep(30)
        try:
            await api(client, path + "/heartbeat", {"token": token})
        except httpx.HTTPError as error:
            if isinstance(error, httpx.HTTPStatusError) and error.response.status_code < 500 and error.response.status_code != 429:
                raise
            print("续约连接暂不可用，当前小批次继续执行；结果先本地保存，恢复后由后台核对租约。")


async def execute(request: CollectionRequest, browser_path: str | None) -> CollectionResult:
    try:
        if os.environ.get("SELECTION_ENGINE", "crawlee") == "edge":
            async with EdgeBrowser(executable=browser_path, **({"navigation_gate": CURRENT_GATE.get()} if CURRENT_GATE.get() else {})) as browser:
                result = await collect(request, browser)
        else:
            from .crawlee_engine import collect_with_crawlee
            result = await collect_with_crawlee(request, browser_path)
    except (OSError, RuntimeError, TimeoutError, ValueError, httpx.HTTPError) as error:
        # 详细浏览器错误留本机日志，不把设备路径或会话材料回传。
        result = CollectionResult(request=request, issues=[CollectionIssue(
            stage="browser", code="browser_failed", message="浏览器执行失败，请检查采集端环境",
            diagnostic_ref=await capture_failure(None, stage="browser", code="browser_failed", message="浏览器执行失败，请检查采集端环境", error=error),
        )])
    result.finished_at = result.finished_at or datetime.now(UTC)
    result.protocol_version = 2
    if result.engine != "playwright":
        result.engine = "edge" if os.environ.get("SELECTION_ENGINE", "crawlee") == "edge" else "crawlee"
    return result


async def execute_with_navigation_retry(
    client: httpx.AsyncClient, path: str, token: str, request: CollectionRequest, browser_path: str | None,
) -> CollectionResult:
    first = await execute(request, browser_path)
    assistance = CURRENT_ASSISTANCE.get()
    codes = [issue.code for issue in first.issues]
    transient_http = bool(codes) and all(re.fullmatch(r"http_(?:408|5[0-9]{2})", code) for code in codes)
    if (
        (first.status != "failed" and not (first.status == "blocked" and transient_http))
        or first.products or first.pages_collected or first.assistance_requested
        or (assistance and assistance.used)
        or any(re.fullmatch(r"http_4[0-9]{2}", code) and code != "http_408" for code in codes)
    ):
        return first

    gate = CURRENT_GATE.get()
    cooldown_result(gate, first)
    reason = next((code for code in codes if re.fullmatch(RETRY_REASON_PATTERN, code)), "collection_failed")
    retry_after = max((issue.retry_after_seconds or 0 for issue in first.issues), default=0)
    delay = max(NAVIGATION_COOLDOWN_SECONDS, retry_after, gate.remaining if gate else 0)
    lease = {"token": token}
    original_reason = re.fullmatch(r"navigation_timeout|navigation_network_error|http_5[0-9]{2}", reason)
    if getattr(client, "reliability_version", None) == 1 and (
        original_reason or getattr(client, "retry_reason_codes", False)
    ):
        lease["retry_notice"] = reason
        first.retry_reason = reason
        try:
            await api(client, path + "/heartbeat", lease)
        except (httpx.HTTPError, RuntimeError):
            print(f"{path}：首次失败通知暂未送达后台，结果回传时补报")
    reference = next((i.diagnostic_ref for i in first.issues if i.diagnostic_ref), "未留档")
    print(f"{path}：{reason}，同批次等待 {delay:.0f} 秒后重试一次。诊断编号 {reference}")
    await asyncio.sleep(delay)
    try:
        # During the wait the regular heartbeat keeps the lease. Confirm it once more
        # before opening a browser, including when the backend was temporarily unreachable.
        await api(client, path + "/heartbeat", lease)
    except (httpx.HTTPError, RuntimeError):
        print(f"{path}：重试前无法确认租约，保留首次失败结果")
        return first

    recorder = CURRENT_DIAGNOSTICS.get()
    marker = CURRENT_DIAGNOSTICS.set(
        DiagnosticRecorder(recorder.root, recorder.task_id, recorder.run_id, request) if recorder else None,
    )
    try:
        final = await execute(request, browser_path)
    finally:
        CURRENT_DIAGNOSTICS.reset(marker)
    final.started_at = first.started_at
    final.retry_reason = first.retry_reason
    return final


async def drain_pending(client: httpx.AsyncClient, spool: Spool) -> bool:
    rows = spool.rows("pending")
    for row in rows:
        try:
            payload = spool.payload(row)
        except (OSError, ValueError):
            spool.update(row, "quarantined", "local_result_invalid")
            print(f"任务 {row['task_id']} 批次 {row['run_id']}：本地文件无效，已隔离，请人工处理")
            continue
        path = f"{row['task_id']}/runs/{row['run_id']}/result"
        try:
            await api(client, path, payload)
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if status in {400, 404, 409, 422}:
                spool.update(row, "quarantined", f"http_{status}")
                print(f"任务 {row['task_id']} 批次 {row['run_id']}：后台未接受旧批次，已隔离留存，请人工确认")
                continue
            spool.update(row, "pending", f"http_{status}")
            raise
        except httpx.HTTPError:
            spool.update(row, "pending", "network_unavailable")
            raise
        spool.update(row, "sent")
        print(f"任务 {row['task_id']} 批次 {row['run_id']}：后台已确认接收")
    return bool(rows)


async def run_once(client: httpx.AsyncClient, directory: Path, browser_path: str | None = None, spool: Spool | None = None) -> bool:
    if spool and await drain_pending(client, spool):
        return True
    gate = getattr(client, "traffic_gate", None)
    if gate is not None and gate.remaining > 0:
        if getattr(client, "reliability_version", None) == 1:
            response = await client.get("capabilities")
            response.raise_for_status()
        return False
    claim_body = {"protocol_version": 2, "sources": ["amazon"], "markets": ["amazon:US"]}
    claim_body["features"] = [name for name in ("search_cursor_v1", "product_watch_v1")
                              if name in getattr(client, "collection_features", [])]
    job = await api(client, "claim", claim_body)
    if job is None:
        return False
    name = spool.claim(job) if spool else None
    path = f"{job['task_id']}/runs/{job['run_id']}"
    token = job["token"]
    beat = asyncio.create_task(heartbeat(client, path, token))
    request = CollectionRequest.model_validate(job["request"])
    private = getattr(client, "private_directory", None)
    gate_marker = CURRENT_GATE.set(gate)
    session_marker = CURRENT_SESSION.set(GuestSessionStore(private / "guest-session.json", f"amazon:US:en-US:{request.postal_code}",
                                                          {"amazon.com", "www.amazon.com"}) if private else None)
    assistance = HumanAssistance(client, path, token) if getattr(client, "assistance_version", None) == 1 else None
    assistance_marker = CURRENT_ASSISTANCE.set(assistance)
    diagnostic_root = Path(os.environ.get("SELECTION_DIAGNOSTIC_DIR", str(directory.parent / "diagnostics")))
    marker = CURRENT_DIAGNOSTICS.set(DiagnosticRecorder(diagnostic_root, job["task_id"], job["run_id"], request))
    try:
        collection = asyncio.create_task(execute_with_navigation_retry(client, path, token, request, browser_path))
    finally:
        CURRENT_DIAGNOSTICS.reset(marker)
        CURRENT_GATE.reset(gate_marker)
        CURRENT_SESSION.reset(session_marker)
        CURRENT_ASSISTANCE.reset(assistance_marker)
    try:
        done, _ = await asyncio.wait({beat, collection}, return_when=asyncio.FIRST_COMPLETED)
        if collection not in done:
            beat.result()
            raise RuntimeError("执行端心跳意外结束")
        result = collection.result()
        result.assistance_requested = bool(assistance and assistance.used)
        result.assistance_resolved = bool(assistance and assistance.resolved)
        result.assistance_outcome = assistance.outcome if assistance and assistance.used else None
        if assistance and assistance.retry_reason:
            result.retry_reason = assistance.retry_reason
        # 回传之前先落盘。回传失败也保留可备份的观测，不记录租约或账号令牌。
        output = save_result(directory, result, name)
        if spool:
            spool.finish(job["task_id"], job["run_id"], output)
        cooldown_result(gate, result)
        if spool:
            if beat.done():
                # 心跳拒绝不妨碍本地留存，补传会由后台判定当前批次是否仍然有效。
                with contextlib.suppress(httpx.HTTPError, RuntimeError):
                    beat.result()
            await drain_pending(client, spool)
            print(f"任务 {job['task_id']} 批次 {job['run_id']}：{result.status}，商品 {len(result.products)}")
            return True
        try:
            if beat.done():
                beat.result()
            for attempt in range(3):
                try:
                    await api(client, path + "/result", {"token": token, "result": result.model_dump(mode="json")})
                    break
                except httpx.HTTPError as error:
                    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code < 500:
                        raise
                    if attempt == 2:
                        raise
                    await asyncio.sleep(2)
        except (httpx.HTTPError, RuntimeError):
            print(f"回传失败，任务 {job['task_id']} 批次 {job['run_id']}，观测保留于 {output.name}")
            raise
        print(f"任务 {job['task_id']} 批次 {job['run_id']}：{result.status}，商品 {len(result.products)}")
        return True
    finally:
        for task in (beat, collection):
            task.cancel()
        for task in (beat, collection):
            with contextlib.suppress(asyncio.CancelledError):
                if not task.done():
                    await task


def validate_api_root(root: str, *, dev_tunnel: bool = False) -> str:
    parsed = urlsplit(root)
    if not parsed.hostname or parsed.scheme not in {"https", "http"}:
        raise ValueError("后台 API 地址必须是有效的 HTTP 或 HTTPS 地址")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("后台 API 地址不应包含账号、密码、查询参数或片段")
    local_hosts = {"localhost", "127.0.0.1", "::1"}
    if dev_tunnel:
        local_hosts.add("selection-dev-relay")
    if parsed.scheme == "http" and parsed.hostname not in local_hosts:
        raise ValueError("跨服务器回传请使用 HTTPS")
    return root.rstrip("/")


async def run(args) -> int:
    for name in ("httpx", "httpcore", "websockets"):
        logging.getLogger(name).setLevel(logging.WARNING)
    root = validate_api_root(
        os.environ.get("SELECTION_API_URL", ""), dev_tunnel=os.environ.get("SELECTION_DEV_TUNNEL") == "1"
    )
    token = os.environ.get("SELECTION_ACCESS_TOKEN", "")
    credentials = os.environ.get("SELECTION_CREDENTIALS_FILE")
    if not token and not credentials:
        raise ValueError("请设置 SELECTION_ACCESS_TOKEN 或 SELECTION_CREDENTIALS_FILE")
    directory = Path(args.output_dir).resolve()
    private = Path(getattr(args, "state_dir", None) or directory.parent / "private").resolve()
    if private == directory or directory in private.parents:
        raise ValueError("私有执行队列须与可备份的批次目录分开")
    engine = os.environ.get("SELECTION_ENGINE", "crawlee")
    if engine not in {"crawlee", "edge"}:
        raise ValueError("SELECTION_ENGINE 仅支持 crawlee 或 edge")
    if engine == "crawlee":
        from .crawlee_engine import check_runtime
        check_runtime()
        from playwright.async_api import async_playwright
        async with async_playwright() as playwright:
            if not Path(args.browser or playwright.chromium.executable_path).is_file():
                raise ValueError("未找到采集浏览器，请先安装 Chromium 或指定 --browser")
    with single_instance(private):
        spool = Spool(private, root, directory)
        spool.recover()
        dev_socket = os.environ.get("SELECTION_DEV_SOCKET") if os.environ.get("SELECTION_DEV_TUNNEL") == "1" else None
        async with CollectorClient(root, token, Path(credentials) if credentials else None, dev_socket=dev_socket) as client:
            client.traffic_gate = TrafficGate(private / "traffic.json")
            client.private_directory = private
            capabilities = await client.get("capabilities")
            capabilities.raise_for_status()
            supported = capabilities.json()
            if supported.get("code") != 0 or 2 not in (supported.get("data") or {}).get("protocol_versions", []):
                raise ValueError("后台尚未支持采集协议 2，请先部署匹配的选品后台版本")
            client.collection_features = (supported.get("data") or {}).get("features", [])
            client.assistance_version = (supported.get("data") or {}).get("assistance_version")
            client.live_desktop = (
                engine == "crawlee" and "assistance_desktop_v1" in client.collection_features
                and bool(os.environ.get("DISPLAY")) and shutil.which("x11vnc") is not None
            )
            client.reliability_version = (supported.get("data") or {}).get("reliability_version")
            client.retry_reason_codes = (supported.get("data") or {}).get("retry_reason_codes") is True
            while True:
                try:
                    found = await run_once(client, directory, args.browser, spool)
                except httpx.HTTPError as error:
                    fatal = isinstance(error, httpx.HTTPStatusError) and error.response.status_code < 500 and error.response.status_code != 429
                    if args.once or fatal:
                        raise
                    print("后台连接暂不可用，本地结果保留，稍后重试；本轮不领取新任务。")
                else:
                    if args.once:
                        if not found:
                            print("当前没有等待采集的任务，本次未打开浏览器。")
                        return 0
                await asyncio.sleep(args.poll_seconds)


def main() -> None:
    parser = argparse.ArgumentParser(description="选品独立采集执行端")
    parser.add_argument("--once", action="store_true", help="领取并处理至多一个任务")
    parser.add_argument("--browser")
    parser.add_argument("--output-dir", default=os.environ.get("SELECTION_BATCH_DIR", ".agent/selection-collector/batches"))
    parser.add_argument("--state-dir", default=os.environ.get("SELECTION_STATE_DIR"))
    parser.add_argument("--poll-seconds", type=int, default=10, choices=range(5, 301), metavar="5..300")
    try:
        raise SystemExit(asyncio.run(run(parser.parse_args())))
    except (httpx.HTTPError, RuntimeError, ValueError):
        print("执行端停止：请检查连接、会话、权限及任务状态；已有本地观测保留。")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
