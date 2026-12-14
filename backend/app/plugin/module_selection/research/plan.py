"""每日目标、人工选类目及按需派发；与研究任务共用请求事务。"""

import hashlib
from collections import Counter
from datetime import UTC, datetime, timedelta
from random import randint
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update

from app.core.exceptions import CustomException
from app.plugin.module_selection.category.crud import CategoryCRUD
from app.plugin.module_selection.category.service import CategoryService
from app.plugin.module_selection.collection.schema import CollectionRequest

from .model import CollectionPlanModel, DailyProductModel, ResearchRunModel, ResearchTaskModel

FEATURE = "search_cursor_v1"
ASSISTANCE_DEFER_SECONDS = 300
MIN_BATCH_REST_SECONDS = 8 * 60
MAX_BATCH_REST_SECONDS = 12 * 60
BUSINESS_ZONE = ZoneInfo("Asia/Shanghai")
# These failures retain the trusted search card and are retried by product maintenance.
RECOVERABLE_DETAIL_CODES = frozenset({"detail_asin_missing", "detail_asin_mismatch", "detail_failed"})


def can_continue_after_detail_failures(result) -> bool:
    if (
        result.status != "partial"
        or not result.delivery_verified
        or result.pages_collected < 1
        or result.next_page is None
        or not result.request.start_page <= result.next_page <= result.request.start_page + result.pages_collected
        or not result.products
        or not result.issues
    ):
        return False
    if any(product.detail_status not in {"completed", "failed"} for product in result.products):
        return False
    missing = {product.asin for product in result.products if product.detail_status == "failed"}
    return (
        all(issue.stage == "detail" and issue.code in RECOVERABLE_DETAIL_CODES for issue in result.issues)
        and {issue.asin for issue in result.issues} == missing
    )



def business_day(instant=None):
    return (instant or datetime.now(UTC)).astimezone(BUSINESS_ZONE).date()


def subplan_key(category_id, keyword):
    normalized = " ".join(keyword.split()).casefold()
    return f"{category_id}:{hashlib.sha256(normalized.encode()).hexdigest()[:24]}"


def keyword_cursor(cursors, category_id, keyword):
    cursor = cursors.get(subplan_key(category_id, keyword), cursors.get(str(category_id), {}))
    if " ".join(cursor.get("keyword", "").split()).casefold() != " ".join(keyword.split()).casefold():
        return {"keyword": keyword, "page": 1, "exhausted": False}
    return cursor


def execution_subplans(selected, categories, cursors):
    result = []
    for category_id in selected:
        node = categories.get(category_id)
        keywords = node["search_keywords"] if node else []
        reason = "类目已删除" if not node else "父类目不参与自动采集" if node["children"] else \
            "类目或上级已停用" if not node["selectable"] else "缺少默认关键词" if not keywords else None
        for keyword in keywords or [""]:
            cursor = keyword_cursor(cursors, category_id, keyword) if keyword else {}
            result.append({"id": subplan_key(category_id, keyword), "category_id": category_id,
                           "name": " / ".join(node["path_names"]) if node else str(category_id),
                           "keyword": keyword, "reason": reason, "exhausted": bool(cursor.get("exhausted")),
                           "next_page": cursor.get("page", 1), "active_task_id": None})
    return result


async def record_observations(db, result):
    counts = Counter((product.platform, business_day(product.observed_at), product.product_id) for product in result.products)
    table = DailyProductModel.__table__
    dialect = db.get_bind().dialect.name
    for (platform, day, product_id), count in counts.items():
        values = {"platform": platform, "business_day": day, "product_id": product_id, "observations": count}
        if dialect == "mysql":
            from sqlalchemy.dialects.mysql import insert

            stmt = insert(table).values(**values).on_duplicate_key_update(observations=table.c.observations + count)
        elif dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert

            stmt = insert(table).values(**values).on_conflict_do_update(
                index_elements=["platform", "business_day", "product_id"],
                set_={"observations": table.c.observations + count},
            )
        else:
            from sqlalchemy.dialects.postgresql import insert

            stmt = insert(table).values(**values).on_conflict_do_update(
                index_elements=["platform", "business_day", "product_id"],
                set_={"observations": table.c.observations + count},
            )
        await db.execute(stmt)


class PlanService:
    def __init__(self, auth, db):
        self.auth, self.db = auth, db

    async def row(self):
        return await self.db.scalar(select(CollectionPlanModel).where(CollectionPlanModel.id == 1)
                                    .execution_options(populate_existing=True))

    @staticmethod
    def resting(plan):
        now = datetime.now(UTC).replace(tzinfo=None)
        return plan is not None and plan.rest_until is not None and plan.rest_until > now

    async def categories(self):
        def flatten(nodes):
            return {item["id"]: item for node in nodes for item in [node, *flatten(node["children"]).values()]}

        return flatten(await CategoryService(self.auth, self.db).tree())

    async def progress(self):
        plan = await self.row()
        day = business_day()
        unique, raw = (await self.db.execute(select(func.count(), func.coalesce(func.sum(DailyProductModel.observations), 0))
                      .where(DailyProductModel.platform == "amazon", DailyProductModel.business_day == day))).one()
        unique, raw = int(unique), int(raw)
        selected = plan.category_ids if plan else []
        categories = await self.categories()
        cursors = plan.cursors if plan and plan.cursor_day == day else {}
        subplans = execution_subplans(selected, categories, cursors)
        category_status = []
        for category_id in selected:
            children = [item for item in subplans if item["category_id"] == category_id]
            category_status.append({"id": category_id, "name": children[0]["name"], "reason": children[0]["reason"],
                                    "exhausted": all(item["exhausted"] for item in children),
                                    "next_page": min(item["next_page"] for item in children)})
        target = plan.daily_target if plan else 1000
        active = await self.db.scalar(select(ResearchTaskModel).where(
            ResearchTaskModel.origin == "automatic", ResearchTaskModel.is_deleted.is_(False),
            ResearchTaskModel.status.in_(["running", "queued"]),
            ~select(ResearchRunModel.id).where(
                ResearchRunModel.id == ResearchTaskModel.active_run_id,
                ResearchRunModel.dispatch_state == "deferred",
            ).exists(),
        ).order_by(ResearchTaskModel.id).limit(1))
        state = "disabled"
        if plan and plan.enabled:
            if plan.paused_reason:
                state = "paused"
            elif active:
                state = "running"
            elif unique >= target:
                state = "target_reached"
            elif not any(not item["reason"] and not item["exhausted"] for item in category_status):
                state = "exhausted"
            else:
                state = "waiting"
        for child in subplans:
            running = active and subplan_key(active.category_id, active.request["keyword"]) == child["id"]
            child["state"] = "running" if running else "disabled" if child["reason"] or not plan or not plan.enabled else \
                "paused" if plan.paused_reason else "exhausted" if child["exhausted"] else \
                "target_reached" if unique >= target else "waiting"
            child["active_task_id"] = active.id if running else None
        return {"revision": plan.revision if plan else 0, "enabled": bool(plan and plan.enabled),
                "daily_target": target, "category_ids": selected, "platform": "amazon", "country": "US",
                "business_day": day, "timezone": "Asia/Shanghai", "unique_products": unique,
                "raw_observations": raw, "duplicates": raw - unique, "remaining": max(0, target - unique),
                "state": state, "paused_reason": plan.paused_reason if plan else None,
                "active_task_id": active.id if active else None, "categories": category_status, "subplans": subplans}

    async def save(self, data):
        # 固定先锁领域目录，再锁任务：与类目维护、任务创建／回传使用同一顺序。
        await CategoryCRUD(self.db).lock()
        plan = await self.row()
        if data.revision != (plan.revision if plan else 0):
            raise CustomException(msg="采集计划已被修改，请刷新后重试", status_code=409)
        categories = await self.categories()
        if data.enabled:
            if not data.category_ids:
                raise CustomException(msg="请先勾选参与自动采集的类目", status_code=400)
            if any(not categories.get(key) or categories[key]["children"] or not categories[key]["selectable"] or not categories[key]["search_keywords"]
                   for key in data.category_ids):
                raise CustomException(msg="请选择已启用且配置默认关键词的末级类目，父类目不参与自动采集", status_code=400)
        if not plan:
            plan = CollectionPlanModel(id=1, owner_id=self.auth.user.id, cursors={})
            self.db.add(plan)
        plan.enabled, plan.daily_target, plan.category_ids = data.enabled, data.daily_target, data.category_ids
        plan.revision = data.revision + 1
        plan.owner_id = self.auth.user.id
        # 保留已推进的游标，重新启用不从第一页循环；新一天自然重置。
        plan.paused_reason = None
        await self.db.flush()
        return await self.progress()

    async def generate(self):
        """调用方已持有目录事务锁，并已优先尝试手动任务。"""
        plan = await self.row()
        if not plan or not plan.enabled or plan.paused_reason or self.resting(plan):
            return None
        state = await self.progress()
        if state["active_task_id"] or state["remaining"] <= 0:
            return None
        day = business_day()
        cursors = dict(plan.cursors) if plan.cursor_day == day else {}
        categories = await self.categories()
        selected = state["subplans"]
        deferred = (await self.db.scalars(select(ResearchTaskModel).join(
            ResearchRunModel, ResearchRunModel.id == ResearchTaskModel.active_run_id,
        ).where(
            ResearchTaskModel.origin == "automatic", ResearchTaskModel.status == "running",
            ResearchTaskModel.plan_day == day, ResearchRunModel.dispatch_state == "deferred",
        ))).all()
        deferred_keys = {subplan_key(row.category_id, row.request["keyword"]) for row in deferred}
        for offset in range(len(selected)):
            index = (plan.next_category + offset) % len(selected)
            child = selected[index]
            if child["reason"] or child["exhausted"] or child["id"] in deferred_keys:
                continue
            node = categories[child["category_id"]]
            key = child["id"]
            cursor = keyword_cursor(cursors, node["id"], child["keyword"])
            if cursor.get("assistance_retry_at", 0) > datetime.now(UTC).timestamp():
                continue
            excluded = list((await self.db.scalars(select(DailyProductModel.product_id).where(
                DailyProductModel.platform == "amazon", DailyProductModel.business_day == day,
            ).order_by(DailyProductModel.product_id))).all())
            # 已持目录锁；resolve 同事务可重入，保存完整历史类目路径。
            _, path = await CategoryService(self.auth, self.db).resolve(node["id"])
            request = CollectionRequest(keyword=child["keyword"], start_page=cursor.get("page", 1),
                                        exclude_product_ids=excluded, max_pages=2,
                                        max_products=min(20, state["remaining"]))
            row = ResearchTaskModel(direction=node["name"], category_id=node["id"], category_path=path,
                                    platform="amazon", country="US", request=request.model_dump(mode="json"),
                                    status="queued", origin="automatic", plan_day=day, owner_id=plan.owner_id,
                                    created_id=plan.owner_id, updated_id=self.auth.user.id)
            self.db.add(row)
            cursors[key] = cursor
            plan.cursors, plan.cursor_day = cursors, day
            plan.next_category = (index + 1) % len(selected)
            await self.db.flush()
            return row.id
        return None

    async def release_expired(self, cutoff):
        """Release an abandoned automatic run without rewinding committed observations."""
        task, run = ResearchTaskModel, ResearchRunModel
        expired = (await self.db.execute(
            select(task.id, run.id).join(run, run.id == task.active_run_id).where(
                task.origin == "automatic", task.platform == "amazon", task.country == "US",
                task.status == "running", task.is_deleted.is_(False),
                run.task_id == task.id, run.status == "running", run.result_hash.is_(None),
                run.dispatch_state.is_(None),
                run.lease_until < cutoff,
            )
        )).all()
        for task_id, run_id in expired:
            changed = await self.db.execute(update(run).where(
                run.id == run_id, run.status == "running",
                run.result_hash.is_(None), run.lease_until < cutoff,
            ).values(status="expired"))
            if changed.rowcount == 1:
                await self.db.execute(update(task).where(
                    task.id == task_id, task.active_run_id == run_id, task.status == "running",
                ).values(status="failed"))

    async def accept(self, task, result, *, dispatched=False):
        await record_observations(self.db, result)
        plan = await self.row()
        if not plan:
            return
        if dispatched and task.origin == "automatic" and result.status == "completed":
            rest = randint(MIN_BATCH_REST_SECONDS, MAX_BATCH_REST_SECONDS)
            plan.rest_until = datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=rest)
        # A worker restarted without a saved result; retain the existing cursor.
        if (
            task.origin == "automatic" and result.status == "failed" and not result.products
            and len(result.issues) == 1 and result.issues[0].stage == "worker"
            and result.issues[0].code == "process_interrupted"
        ):
            return
        local_assistance_failure = (
            result.status in {"blocked", "partial"}
            and result.assistance_requested
            and not result.assistance_resolved
            and result.assistance_outcome == "local_error"
            and bool(result.issues)
            and all(issue.code in {"captcha", "human_verification"} for issue in result.issues)
        )
        if local_assistance_failure:
            if task.origin != "automatic" or task.plan_day != plan.cursor_day or task.plan_day != business_day():
                return
            cursors = dict(plan.cursors)
            key = subplan_key(task.category_id, task.request["keyword"])
            cursor = keyword_cursor(cursors, task.category_id, task.request["keyword"])
            cursors[key] = {**cursor, "assistance_retry_at": int(datetime.now(UTC).timestamp()) + ASSISTANCE_DEFER_SECONDS}
            plan.cursors = cursors
            return
        can_continue = result.status == "completed" or can_continue_after_detail_failures(result)
        if not can_continue:
            # 人机验证、市场异常及其他非单品详情故障仍需人工检查。
            plan.paused_reason = f"任务 {task.id} 未完整完成，请查看批次原因，检查后重新保存启用"
        if task.origin != "automatic" or task.plan_day != plan.cursor_day:
            return
        cursors = dict(plan.cursors)
        key = subplan_key(task.category_id, task.request["keyword"])
        cursor = keyword_cursor(cursors, task.category_id, task.request["keyword"])
        if can_continue and result.next_page is not None:
            cursors[key] = {**cursor, "page": min(100, result.next_page),
                            "exhausted": result.search_exhausted or result.next_page > 100}
            plan.cursors = cursors

    async def cancel_automatic(self, task):
        if task.origin == "automatic":
            await self.db.execute(update(CollectionPlanModel).where(CollectionPlanModel.id == 1).values(
                paused_reason=f"自动任务 {task.id} 已人工取消，检查后重新保存启用",
            ))
