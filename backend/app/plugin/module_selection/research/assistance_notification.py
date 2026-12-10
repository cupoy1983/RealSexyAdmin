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
from app.plugin.infra.integration.dingtalk_ai_notifications import (
    load_ai_notification_config,
    notification_group_id,
    send_ai_group_notice,
)
from app.plugin.module_selection.collection.schema import CollectionResult


def reminder_text(task_id: int, run_id: int, deadline: float) -> str:
    deadline_text = datetime.fromtimestamp(deadline, timezone(timedelta(hours=8))).strftime("%m-%d %H:%M:%S")
    entry = os.environ.get("SELECTION_RESEARCH_URL", "").strip()
    if entry:
        parsed = urlsplit(entry)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query:
            entry = ""
    entry = entry or "http://127.0.0.1:5174/web/#/selection/research"
    return (
        f"选品采集需要人工验证\n任务 {task_id}，批次 {run_id}，截止北京时间 {deadline_text}。\n"
        f"请打开 {entry} ，找到该任务，点「查看批次」。完成验证后点「验证完成，继续采集」。"
    )


async def notify_verification(redis, image_key, task_id, run_id):
    try:
        raw = await redis.get(image_key)
        if not raw:
            return
        frame = json.loads(raw)
        now = time.time()
        if (
            frame["code"] not in {"captcha", "human_verification"}
            or now - frame["received_at"] > 8
            or frame["deadline"] <= now
        ):
            return
        config = load_ai_notification_config()
        if config is None:
            return
        key = f"selection:assistance:{task_id}:{run_id}:dingtalk"
        # Claim before the network call. A timed-out request may have reached DingTalk.
        if await redis.set(key, "claimed", nx=True, ex=3600):
            await send_ai_group_notice(redis, config, reminder_text(task_id, run_id, frame["deadline"]))
            logger.info(f"采集验证钉钉通知已发送：任务 {task_id}，批次 {run_id}")
    except Exception as exc:
        logger.warning(f"采集验证钉钉通知失败：任务 {task_id}，批次 {run_id}，{type(exc).__name__}")


async def notify_batch_issues(redis, task_id: int, run_id: int, result: CollectionResult) -> None:
    states = {"failed": "失败", "blocked": "访问受阻", "partial": "部分完成", "completed": "已完成"}
    if not result.issues and result.status not in {"failed", "partial", "blocked"}:
        return
    try:
        config = load_ai_notification_config()
        if config is None:
            return
        key = f"selection:batch:{task_id}:{run_id}:dingtalk"
        # Duplicate result submissions and concurrent callbacks must not send the same alert.
        if not await redis.set(key, "claimed", nx=True, ex=7 * 86400):
            return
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
        await send_ai_group_notice(
            redis, config,
            f"选品采集异常｜任务 {task_id}，批次 {run_id}，{states[result.status]}\n"
            f"已保留 {len(result.products)} 件商品，{completed} 件详情完整。\n"
            f"异常共 {len(result.issues)} 项：{reasons or '查看批次记录'}。",
        )
        logger.info(f"采集批次异常钉钉通知已发送：任务 {task_id}，批次 {run_id}")
    except Exception as exc:
        logger.warning(f"采集批次异常钉钉通知失败：任务 {task_id}，批次 {run_id}，{type(exc).__name__}")


_pending_notifications: set[asyncio.Task] = set()


def schedule_verification(redis, image_key, task_id, run_id):
    if notification_group_id():
        notification = asyncio.create_task(notify_verification(redis, image_key, task_id, run_id))
        _pending_notifications.add(notification)
        notification.add_done_callback(_pending_notifications.discard)
