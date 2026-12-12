"""Send selection collection alerts through the configured DingTalk robot."""

import asyncio
import json
import os
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from app.core.logger import logger
from app.plugin.module_selection.collection.schema import CollectionResult
from app.plugin.module_selection.collector.reliability import deliver, enqueue, first_failure


def reminder_text(task_id: int, run_id: int, deadline: float | None) -> str:
    entry = os.environ.get("SELECTION_RESEARCH_URL", "").strip()
    if entry:
        parsed = urlsplit(entry)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query:
            entry = ""
    entry = entry or "http://127.0.0.1:5174/web/#/selection/research"
    if deadline is None:
        wait = "批次正在等待，实时操作窗口可随时打开，每次最多 10 分钟。"
    else:
        deadline_text = datetime.fromtimestamp(deadline, timezone(timedelta(hours=8))).strftime("%m-%d %H:%M:%S")
        wait = f"截止北京时间 {deadline_text}。"
    return (f"选品采集需要人工验证\n任务 {task_id}，批次 {run_id}，{wait}\n"
            f"请打开 {entry} ，找到该任务，点「查看批次」。完成验证后点「验证完成，继续采集」。")


async def notify_verification(redis, image_key, task_id, run_id):
    try:
        raw = await redis.get(image_key)
        if not raw:
            return
        frame = json.loads(raw)
        now = time.time()
        if (
            frame["code"] not in {"captcha", "human_verification"}
            or frame.get("state") not in {"preparing", "waiting", "frame_unavailable", "desktop"}
            or now - frame["received_at"] > 8
            or (frame.get("deadline") is not None and frame["deadline"] <= now)
        ):
            return
        deadline = frame.get("deadline")
        occurrence = int(deadline * 1000) if deadline else f"desktop:{frame.get('episode') or 1}"
        event = f"batch:{task_id}:{run_id}:verification:{occurrence}"
        member = await enqueue(redis, event, reminder_text(task_id, run_id, deadline))
        await deliver(redis, member)
    except Exception as exc:
        logger.warning(f"采集验证钉钉通知失败：任务 {task_id}，批次 {run_id}，{type(exc).__name__}")


async def queue_batch_issues(redis, task_id: int, run_id: int, result: CollectionResult) -> list[str]:
    states = {"failed": "失败", "blocked": "访问受阻", "partial": "部分完成", "completed": "已完成"}
    retry_reason = getattr(result, "retry_reason", None)
    local_error = result.assistance_outcome == "local_error"
    if local_error and not retry_reason:
        retry_reason = "assistance_local_error"
    if not retry_reason and not result.issues and result.status not in {"failed", "partial", "blocked"}:
        return []
    pending = []
    if retry_reason:
        pending.append(await first_failure(redis, task_id, run_id, retry_reason))
    counts = Counter(
        i.code if re.fullmatch(r"[a-z][a-z0-9_]{0,47}", i.code) else "other"
        for i in result.issues
    )
    labels = {
        "navigation_failed": "初始页面导航失败",
        "navigation_timeout": "初始页面导航超时",
        "navigation_network_error": "初始页面连接错误",
        "detail_asin_missing": "详情页主商品 ASIN 缺失",
        "detail_asin_mismatch": "详情页主商品 ASIN 不符",
        "human_verification": "人机验证",
        "captcha": "人机验证",
    }
    reasons = "、".join(f"{labels.get(code, code)} × {count}" for code, count in counts.most_common(8))
    completed = sum(product.detail_status == "completed" for product in result.products)
    if local_error:
        reasons = f"人工验证协助发生技术错误；{reasons}" if reasons else "人工验证协助发生技术错误"
    title = "选品采集重试结果" if result.retry_reason else "选品采集异常"
    member = await enqueue(
        redis, f"batch:{task_id}:{run_id}:final",
        f"{title}｜任务 {task_id}，批次 {run_id}，{states[result.status]}\n"
        f"已保留 {len(result.products)} 件商品，{completed} 件详情完整。\n"
        f"异常共 {len(result.issues)} 项：{reasons or ('无' if result.status == 'completed' else '查看批次记录')}。",
    )
    return [*pending, member]


async def notify_batch_issues(redis, task_id: int, run_id: int, result: CollectionResult) -> None:
    try:
        for member in await queue_batch_issues(redis, task_id, run_id, result):
            await deliver(redis, member)
    except Exception as exc:
        logger.warning(f"采集批次异常钉钉通知失败：任务 {task_id}，批次 {run_id}，{type(exc).__name__}")


_pending_notifications: set[asyncio.Task] = set()


def schedule_verification(redis, image_key, task_id, run_id):
    notification = asyncio.create_task(notify_verification(redis, image_key, task_id, run_id))
    _pending_notifications.add(notification)
    notification.add_done_callback(_pending_notifications.discard)
