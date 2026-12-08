"""有效批次的临时人工接管；图片与输入只使用短寿命私有缓存。"""

import json
import secrets
import time

from .assistance_notification import schedule_verification
from .model import ResearchRunModel
from .service import ResearchService, conflict, utcnow


class AssistanceService:
    def __init__(self, auth, db, redis):
        self.research, self.db, self.redis = ResearchService(auth, db), db, redis

    async def active(self, task_id, run_id):
        task = await self.research.task(task_id)
        run = await self.db.get(ResearchRunModel, run_id)
        if run is None or run.task_id != task_id or task.active_run_id != run_id or task.status != "running" or run.status != "running" or run.lease_until < utcnow():
            raise conflict("该批次已结束或租约失效，不能操作浏览器")

    @staticmethod
    def keys(task_id, run_id):
        prefix = f"selection:assistance:{task_id}:{run_id}:"
        return prefix + "frame", prefix + "command", prefix + "deadline"

    async def publish(self, task_id, run_id, frame):
        await self.active(task_id, run_id)
        image_key, command_key, deadline_key = self.keys(task_id, run_id)
        if frame.state == "closed":
            await self.redis.delete(image_key, command_key, deadline_key)
            return None
        now = time.time()
        await self.redis.set(deadline_key, str(now + 600), ex=610, nx=True)
        deadline = float(await self.redis.get(deadline_key))
        if deadline <= now:
            await self.redis.delete(image_key, command_key)
            return {"action": "stop", "reason": "人工接管等待超时"}
        value = frame.model_dump()
        value.update(received_at=now, deadline=deadline)
        previous = await self.redis.get(image_key)
        if previous:
            previous = json.loads(previous)
            if now - previous.get("received_at", 0) <= 8 and all(
                previous.get(key) == value.get(key) for key in ("state", "code", "image", "width", "height")
            ):
                value["frame_id"] = previous["frame_id"]
        await self.redis.set(image_key, json.dumps(value), ex=12)
        if frame.code in {"captcha", "human_verification"}:
            schedule_verification(self.redis, image_key, task_id, run_id)
        command = await self.redis.getdel(command_key)
        return json.loads(command) if command else None

    async def view(self, task_id, run_id):
        await self.active(task_id, run_id)
        raw = await self.redis.get(self.keys(task_id, run_id)[0])
        return json.loads(raw) if raw else None

    async def command(self, task_id, run_id, data):
        frame = await self.view(task_id, run_id)
        if not frame or frame["frame_id"] != data.frame_id or time.time() - frame["received_at"] > 8 or frame["deadline"] <= time.time():
            raise conflict("截图已过期，请刷新后操作")
        if data.action == "click" and (data.x is None or data.y is None or data.x >= frame["width"] or data.y >= frame["height"]):
            raise conflict("点击位置超出当前页面")
        if data.action == "text" and not data.secret:
            raise conflict("请填写验证码内容")
        command = {**data.model_dump(), "id": secrets.token_hex(16)}
        accepted = await self.redis.set(self.keys(task_id, run_id)[1], json.dumps(command), ex=8, nx=True)
        if not accepted:
            raise conflict("前一操作尚在处理，请等待页面刷新")
