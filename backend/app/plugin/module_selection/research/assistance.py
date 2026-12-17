"""有效批次的临时人工接管；图片与输入只使用短寿命私有缓存。"""

import json
import os
import secrets
import time
from datetime import timedelta
from math import ceil

import httpx
from sqlalchemy import select

from ..category.crud import CategoryCRUD

from ..collector.dispatch_client import BatchDispatchClient
from .assistance_notification import schedule_verification
from .desktop import collector_offer, offer, revoke
from .model import ResearchRunModel
from .service import ResearchService, conflict, utcnow


class AssistanceService:
    def __init__(self, auth, db, redis):
        self.research, self.db, self.redis = ResearchService(auth, db), db, redis

    async def active(self, task_id, run_id):
        task = await self.research.task(task_id)
        run = await self.db.get(ResearchRunModel, run_id)
        if (
            run is None or run.task_id != task_id or task.active_run_id != run_id
            or task.status != "running" or run.status != "running"
            or (run.dispatch_state is None and run.lease_until < utcnow())
        ):
            raise conflict("该批次已结束或租约失效，不能操作浏览器")
        return run

    @staticmethod
    def keys(task_id, run_id):
        prefix = f"selection:assistance:{task_id}:{run_id}:"
        return prefix + "frame", prefix + "command", prefix + "deadline", prefix + "status"

    async def publish(self, task_id, run_id, frame):
        await self.active(task_id, run_id)
        image_key, command_key, deadline_key, status_key = self.keys(task_id, run_id)
        now = time.time()
        if frame.state in {"closed", "cooldown"}:
            await revoke(self.redis, task_id, run_id)
            await self.redis.delete(image_key, command_key, deadline_key)
            ttl = ceil(max((frame.resume_at or now) - now, 0)) + 600
            await self.redis.set(status_key, frame.model_dump_json(exclude={"image", "frame_id"}), ex=ttl)
            return None
        if frame.state == "desktop":
            status = frame.model_dump(exclude={"image", "frame_id"})
            status["received_at"] = now
            await self.redis.set(status_key, json.dumps(status), ex=30)
            schedule_verification(self.redis, status_key, task_id, run_id)
            command = await self.redis.getdel(command_key)
            if command:
                return json.loads(command)
            return await collector_offer(self.redis, task_id, run_id)
        await self.redis.set(deadline_key, str(now + 600), ex=610, nx=True)
        deadline = float(await self.redis.get(deadline_key))
        if deadline <= now:
            await self.redis.delete(image_key, command_key)
            return {"action": "stop", "reason": "人工接管等待超时"}
        value = frame.model_dump()
        value.update(received_at=now, deadline=deadline)
        status = {key: item for key, item in value.items() if key not in {"image", "frame_id"}}
        await self.redis.set(status_key, json.dumps(status), ex=ceil(deadline - now) + 10)
        if frame.code in {"captcha", "human_verification"}:
            schedule_verification(self.redis, status_key, task_id, run_id)
        if frame.state != "waiting":
            await self.redis.delete(image_key)
            command = await self.redis.getdel(command_key)
            command = json.loads(command) if command else None
            return command if command and command["action"] == "reload" else None
        previous = await self.redis.get(image_key)
        if previous:
            previous = json.loads(previous)
            if now - previous.get("received_at", 0) <= 8 and all(
                previous.get(key) == value.get(key) for key in ("state", "code", "image", "width", "height")
            ):
                value["frame_id"] = previous["frame_id"]
        await self.redis.set(image_key, json.dumps(value), ex=8)
        command = await self.redis.getdel(command_key)
        command = json.loads(command) if command else None
        if command and command["action"] != "reload" and command["frame_id"] != value["frame_id"]:
            return None
        return command

    async def view(self, task_id, run_id):
        run = await self.active(task_id, run_id)
        if run.dispatch_state is not None:
            if run.dispatch_state == "pending":
                return {"state": "collecting", "message": "等待后台将本批次派给 Collector。"}
            if run.dispatch_state in {"active", "deferred", "resuming"}:
                return await self.direct_status(run_id)
            return None
        image_key, _, _, status_key = self.keys(task_id, run_id)
        raw = await self.redis.get(status_key)
        if not raw:
            return None
        status = json.loads(raw)
        if status.get("deadline") and status["deadline"] <= time.time():
            return {**status, "state": "closed", "message": "原验证窗口已失效"}
        if status["state"] == "waiting":
            image = await self.redis.get(image_key)
            if image:
                return json.loads(image)
            status["state"] = "frame_unavailable"
            status["message"] = "画面暂不可用，正在等待最新截图"
        return status

    async def command(self, task_id, run_id, data):
        run = await self.active(task_id, run_id)
        if run.dispatch_state is not None:
            if data.action != "resume" or run.dispatch_state != "active":
                raise conflict("请在实时窗口完成验证后点击继续")
            return await self.direct_call("desktop_command", run_id, "resume")
        frame = await self.view(task_id, run_id)
        if frame and frame["state"] == "desktop":
            if data.action not in {"resume", "stop"}:
                raise conflict("请在实时窗口中操作浏览器")
        elif data.action == "reload":
            if not frame or not frame.get("reload_supported") or frame["state"] not in {"waiting", "frame_unavailable"}:
                raise conflict("原验证页面已无法刷新")
        elif not frame or not data.frame_id or frame.get("frame_id") != data.frame_id or time.time() - frame["received_at"] > 8:
            raise conflict("截图已过期，请刷新后操作")
        if data.action == "click" and (data.x is None or data.y is None or data.x >= frame["width"] or data.y >= frame["height"]):
            raise conflict("点击位置超出当前页面")
        if data.action == "text" and not data.secret:
            raise conflict("请填写验证码内容")
        command = {**data.model_dump(), "id": secrets.token_hex(16)}
        accepted = await self.redis.set(
            self.keys(task_id, run_id)[1], json.dumps(command), ex=30 if data.action == "reload" else 8, nx=True,
        )
        if not accepted:
            raise conflict("前一操作尚在处理，请等待页面刷新")

    async def desktop(self, task_id, run_id):
        run = await self.active(task_id, run_id)
        status = await self.view(task_id, run_id)
        if status and status.get("network_reopen"):
            await CategoryCRUD(self.db).lock()
            await self.db.refresh(run, with_for_update=True)
            if run.status != "running" or run.dispatch_state not in {"active", "deferred"}:
                raise conflict("批次已变更，请刷新后重试")
            other = await self.db.scalar(select(ResearchRunModel.id).where(
                ResearchRunModel.id != run_id, ResearchRunModel.dispatch_state.in_(("pending", "active", "resuming", "receipt")),
            ).limit(1))
            if other is not None:
                raise conflict("Collector 正在执行其他批次，请在执行位空闲后重新打开")
            await self.direct_call("reopen", run_id)
            run.dispatch_state = "active"
            run.lease_until = utcnow() + timedelta(minutes=5)
        elif run.dispatch_state not in {None, "active"} or not status or status["state"] != "desktop":
            raise conflict("当前批次没有等待实时接管")
        return await offer(self.redis, task_id, run_id, http_transport=status.get("http_transport", False),
                           direct=run.dispatch_state is not None)

    @staticmethod
    async def direct_call(method, *args):
        try:
            async with BatchDispatchClient.from_file(os.environ["SELECTION_DISPATCH_CREDENTIALS_FILE"]) as client:
                return await getattr(client, method)(*args)
        except (httpx.HTTPError, OSError, KeyError, ValueError, RuntimeError):
            raise conflict("Collector 的验证现场暂不可用，请稍后重试") from None

    async def diagnostic(self, task_id, run_id):
        await self.research.task(task_id)
        run = await self.db.get(ResearchRunModel, run_id)
        if run is None or run.task_id != task_id or run.dispatch_state is None:
            raise conflict("该批次的 Collector 诊断不可用")
        return await self.direct_call("diagnostic", run_id)

    async def direct_status(self, run_id):
        batch = await self.direct_call("status", run_id)
        state = batch["state"]
        progress = batch.get("progress") or {}
        code = (progress.get("verification") or {}).get("code", "human_verification")
        timeout = progress.get("retry_reason") == "navigation_timeout" or code == "navigation_timeout"
        evidence = {"retry_reason": "navigation_timeout", "failure_stage": progress.get("failure_stage") or "browser",
                    "diagnostic_ref": progress.get("diagnostic_ref")} if timeout else {}
        if state == "cooldown":
            return {**evidence, "state": "cooldown", "code": code, "resume_at": batch["ready_at"], "message": "验证已通过，等待冷却结束"}
        if state in {"waiting_human", "waiting_reopen", "reopening", "reopening_active"}:
            message = progress.get("verification_message") or "等待人工接管验证"
            if state == "waiting_reopen":
                message = "原浏览器已退出，点击接管后将重新打开受阻页面"
            return {**evidence, "state": "desktop", "code": code, "message": message,
                    "reopen_required": state == "waiting_reopen",
                    "desktop_failed": state == "waiting_human" and progress.get("desktop_failed", False),
                    "verification_check": progress.get("verification_check") if state == "waiting_human" else None}
        ready_at = batch.get("ready_at") or 0
        if state == "retry_waiting" or (state == "running" and ready_at > time.time()):
            return {**evidence, "state": "retry_waiting", "resume_at": ready_at, "message": "采集中断，本批次等待自动重试。",
                    "network_reopen": timeout and state == "retry_waiting"}
        messages = {
            "queued": "Collector 已接单，等待开始采集。",
            "running": "Collector 正在执行本批次，完成后回传结果。",
            "complete": "Collector 已生成批次结果，等待后台接收。",
        }
        if state in messages:
            return {**evidence, "state": "collecting", "message": messages[state]}
        return None
