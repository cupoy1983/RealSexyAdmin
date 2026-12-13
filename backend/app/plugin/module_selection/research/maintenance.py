"""人工选类目内的分层复采；复用唯一跟踪队列，不开启发现采集。"""
from collections import Counter
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update

from app.core.exceptions import CustomException
from app.plugin.module_selection.category.crud import CategoryCRUD

from .crud import utc_timestamp
from .model import CollectionPlanModel, ProductMaintenancePolicyModel, ProductObservationModel, ProductWatchModel, ResearchRunModel, ResearchTaskModel
from .plan import PlanService

DEFAULT_HOURS = {"focus": 24, "candidate": 168, "ordinary": 720}
HUMAN_REQUIRED = {"captcha", "human_verification", "access_denied", "http_401", "http_403",
                  "login_required", "age_verification", "unexpected_host", "currency_unverified", "delivery_changed"}


def now():
    return datetime.now(UTC).replace(tzinfo=None)


def interval(policy, tier):
    return getattr(policy, tier + "_hours") if policy else DEFAULT_HOURS[tier]


def progress(watch, in_scope, successful_at=None, enabled=True):
    success = watch.last_success_at if watch and watch.last_success_at else successful_at
    hours = watch.interval_hours if watch else DEFAULT_HOURS["ordinary"]
    status = "out_of_scope" if not in_scope else "unmanaged" if not watch else \
        "disabled" if not watch.enabled or not enabled else "paused" if watch.paused_reason else \
        "running" if watch.active_task_id else "retry_waiting" if watch.retry_count or watch.last_error else "scheduled"
    return {"tier": watch.tier if watch else "ordinary", "in_scope": in_scope,
            "state": status, "interval_hours": hours, "last_success_at": utc_timestamp(success),
            "last_attempt_at": utc_timestamp(watch.last_attempt_at) if watch else None,
            "next_due": utc_timestamp(watch.next_due) if watch and in_scope else None,
            "retry_count": watch.retry_count if watch else 0, "last_error": watch.last_error if watch else None,
            "freshness": "unavailable" if success is None else "stale" if success + timedelta(hours=hours) <= now() else "fresh"}


class MaintenanceService:
    def __init__(self, auth, db):
        self.auth, self.db = auth, db

    async def row(self):
        return await self.db.get(ProductMaintenancePolicyModel, 1, populate_existing=True)

    async def selected(self):
        plan = await self.db.get(CollectionPlanModel, 1, populate_existing=True)
        return list(plan.category_ids) if plan else []

    async def scope(self, policy=None):
        policy = policy or await self.row()
        selected = set(await self.selected())
        categories = await PlanService(self.auth, self.db).categories()
        requested = set(policy.category_ids) if policy else selected
        return {key for key in selected & requested if key in categories
                and categories[key]["selectable"] and not categories[key]["children"]}

    async def detail(self):
        policy = await self.row()
        selected, scope = await self.selected(), await self.scope(policy)
        categories = await PlanService(self.auth, self.db).categories()
        watches = (await self.db.scalars(select(ProductWatchModel))).all()
        return {"revision": policy.revision if policy else 0, "enabled": bool(policy and policy.enabled),
                "category_ids": policy.category_ids if policy else selected,
                "selected_categories": [{"id": key, "name": " / ".join(categories[key]["path_names"])}
                                        for key in selected if key in categories],
                "effective_category_ids": sorted(scope), "max_retries": policy.max_retries if policy else 3,
                **{tier + "_hours": interval(policy, tier) for tier in DEFAULT_HOURS},
                "counts": dict(Counter(w.tier for w in watches if w.category_id in scope and w.enabled)),
                "paused": sum(bool(w.paused_reason) for w in watches if w.category_id in scope),
                "retry_waiting": sum(bool((w.retry_count or w.last_error) and not w.paused_reason) for w in watches if w.category_id in scope and w.enabled)}

    async def save(self, data):
        await CategoryCRUD(self.db).lock()
        policy = await self.row()
        if data.revision != (policy.revision if policy else 0):
            raise CustomException(msg="商品维护配置已变更，请刷新重试", status_code=409)
        selected = set(await self.selected())
        if not set(data.category_ids) <= selected:
            raise CustomException(msg="只能维护采集计划中已选定的类目", status_code=400)
        categories = await PlanService(self.auth, self.db).categories()
        if data.enabled and (not data.category_ids or any(key not in categories or not categories[key]["selectable"]
                                                        or categories[key]["children"] for key in data.category_ids)):
            raise CustomException(msg="请选择已启用的选定末级类目", status_code=400)
        if policy is None:
            policy = ProductMaintenancePolicyModel(id=1, owner_id=self.auth.user.id)
            self.db.add(policy)
        for key in ["enabled", "category_ids", "focus_hours", "candidate_hours", "ordinary_hours", "max_retries"]:
            setattr(policy, key, getattr(data, key))
        policy.revision, policy.owner_id = data.revision + 1, self.auth.user.id
        await self.db.flush()
        if policy.enabled:
            await self.sync(policy)
        return await self.detail()

    async def sync(self, policy=None):
        policy = policy or await self.row()
        if not policy or not policy.enabled:
            return
        scope = await self.scope(policy)
        if not scope:
            return
        await self.expire_leases(policy, scope)
        observation = ProductObservationModel
        ranked = select(observation.id, func.row_number().over(
            partition_by=(observation.asin, observation.postal_code),
            order_by=(observation.observed_at.desc(), observation.id.desc()),
        ).label("position")).where(observation.category_id.in_(scope)).subquery()
        latest = (await self.db.scalars(select(observation).join(ranked, ranked.c.id == observation.id)
                                       .where(ranked.c.position == 1))).all()
        successes = await self.successes()
        watches = {(w.asin, w.postal_code): w for w in (await self.db.scalars(select(ProductWatchModel))).all()}
        current = now()
        for product in latest:
            key = product.asin, product.postal_code
            success = successes.get(key)
            watch = watches.get(key)
            if watch is None:
                watch = ProductWatchModel(asin=product.asin, postal_code=product.postal_code,
                    category_id=product.category_id, enabled=True, managed=True, tier="ordinary", revision=1,
                    interval_hours=policy.ordinary_hours,
                    next_due=success + timedelta(hours=policy.ordinary_hours) if success and product.payload.get("detail_status") == "completed" else current,
                    owner_id=policy.owner_id, retry_count=0, last_success_at=success,
                    last_attempt_at=product.observed_at,
                    last_error="历史详情未完成，等待补采" if product.payload.get("detail_status") != "completed" else None)
                self.db.add(watch)
                watches[key] = watch
            elif watch.category_id in scope:
                desired = interval(policy, watch.tier)
                if watch.interval_hours != desired:
                    if not watch.active_task_id and not watch.retry_count:
                        watch.next_due = max(current, watch.next_due + timedelta(hours=desired - watch.interval_hours))
                    watch.interval_hours = desired
                    watch.revision += 1
                if success and (not watch.last_success_at or success > watch.last_success_at):
                    watch.last_success_at = success
                if product.payload.get("detail_status") != "completed" and not watch.paused_reason and not watch.active_task_id and (
                    watch.last_attempt_at is None or product.observed_at > watch.last_attempt_at
                ):
                    watch.next_due, watch.last_attempt_at = current, product.observed_at
                    watch.last_error = "最近详情未完成，等待补采"
        await self.db.flush()

    async def expire_leases(self, policy, scope):
        # Use the lease authority's clock, just as heartbeat and result submission do.
        from .service import utcnow

        rows = (await self.db.execute(select(ProductWatchModel, ResearchTaskModel, ResearchRunModel).join(
            ResearchTaskModel, ResearchTaskModel.id == ProductWatchModel.active_task_id,
        ).join(ResearchRunModel, ResearchRunModel.id == ResearchTaskModel.active_run_id).where(
            ProductWatchModel.category_id.in_(scope), ResearchTaskModel.status == "running",
            ResearchRunModel.dispatch_state.is_(None),
            ResearchRunModel.status == "running", ResearchRunModel.lease_until < utcnow(),
        ))).all()
        for watch, task, run in rows:
            changed = await self.db.execute(update(ResearchRunModel).where(
                ResearchRunModel.id == run.id, ResearchRunModel.status == "running",
                ResearchRunModel.lease_until < utcnow(),
            ).values(status="expired"))
            if changed.rowcount != 1:
                continue
            task.status, run.status, watch.active_task_id = "failed", "expired", None
            self.defer(watch, policy, "执行租约已过期，旧批次保留，等待受控补采")

    @staticmethod
    def defer(watch, policy, message, retry_after=0, requires_human=False):
        watch.last_error = message[:256]
        watch.retry_count += 1
        if requires_human:
            watch.paused_reason = "需要人工处理：" + watch.last_error[:230]
        elif watch.retry_count > policy.max_retries:
            watch.paused_reason = f"已达到 {policy.max_retries} 次自动补采上限，请人工检查：" + watch.last_error[:190]
        else:
            delay = [900, 3600, 10800, 21600, 43200][watch.retry_count - 1]
            watch.next_due = now() + timedelta(seconds=max(delay, retry_after))
            watch.paused_reason = None

    async def successes(self, keys=None):
        observation = ProductObservationModel
        query = select(observation.asin, observation.postal_code, func.max(observation.observed_at)).where(
            observation.payload["detail_status"].as_string() == "completed",
        ).group_by(observation.asin, observation.postal_code)
        if keys is not None:
            query = query.where(observation.asin.in_({key[0] for key in keys}))
        return {(asin, postal): stamp for asin, postal, stamp in (await self.db.execute(query)).all()}

    async def assign(self, data):
        await CategoryCRUD(self.db).lock()
        policy = await self.row()
        if not policy or data.category_id not in await self.scope(policy):
            raise CustomException(msg="该商品不属于已选定的维护类目", status_code=400)
        exists = await self.db.scalar(select(ProductObservationModel.id).where(
            ProductObservationModel.asin == data.asin, ProductObservationModel.postal_code == data.postal_code,
            ProductObservationModel.category_id == data.category_id,
        ).limit(1))
        if not exists:
            raise CustomException(msg="请先在所选类目采集该商品，再设置维护级别", status_code=400)
        watch = await self.db.scalar(select(ProductWatchModel).where(
            ProductWatchModel.asin == data.asin, ProductWatchModel.postal_code == data.postal_code))
        if data.revision != (watch.revision if watch else 0):
            raise CustomException(msg="商品维护安排已变更，请刷新重试", status_code=409)
        if watch and watch.active_task_id and data.retry_now:
            raise CustomException(msg="该商品正在采集，请勿重复补采", status_code=409)
        success = (await self.successes([(data.asin, data.postal_code)])).get((data.asin, data.postal_code))
        if not watch:
            watch = ProductWatchModel(asin=data.asin, postal_code=data.postal_code, next_due=now())
            self.db.add(watch)
        watch.tier, watch.managed, watch.enabled = data.tier, data.tier != "focus", True
        watch.category_id, watch.owner_id, watch.revision = data.category_id, self.auth.user.id, data.revision + 1
        watch.interval_hours = interval(policy, data.tier)
        if not watch.active_task_id:
            watch.next_due = max(now(), success + timedelta(hours=watch.interval_hours)) if success and not data.retry_now else now()
        watch.last_success_at, watch.last_error, watch.paused_reason, watch.retry_count = success, None, None, 0
        await self.db.flush()
        return progress(watch, True)

    async def finish(self, watch, result):
        """返回 True 表示维护策略已处理；旧手工跟踪在未启用策略时沿用旧规则。"""
        policy = await self.row()
        if not policy or not policy.enabled or watch.category_id not in await self.scope(policy):
            return False
        if result is not None:
            watch.last_attempt_at = result.started_at.astimezone(UTC).replace(tzinfo=None)
        good = result and result.status == "completed" and result.products and all(
            p.detail_status == "completed" for p in result.products)
        if good:
            watch.last_success_at = max(p.observed_at for p in result.products).astimezone(UTC).replace(tzinfo=None)
            watch.last_error, watch.paused_reason, watch.retry_count = None, None, 0
            return False  # Existing completion code advances the regular schedule.
        issues = result.issues if result else []
        self.defer(watch, policy, issues[0].message if issues else "任务取消或租约失效",
                   max((i.retry_after_seconds or 0 for i in issues), default=0),
                   result is None or any(i.code in HUMAN_REQUIRED for i in issues))
        return True
