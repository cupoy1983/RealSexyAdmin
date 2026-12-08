"""跨批次商品观测及显式竞品跟踪，沿用研究任务事务与权限。"""
import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, func, select
from sqlalchemy.orm import aliased

from app.core.exceptions import CustomException
from app.plugin.module_selection.category.crud import CategoryCRUD
from app.plugin.module_selection.category.service import CategoryService
from app.plugin.module_selection.collection.schema import CollectionRequest

from .crud import utc_timestamp
from .model import ProductObservationModel as Observation
from .model import ProductWatchModel as Watch
from .model import ResearchTaskModel as Task

WATCH_FEATURE = "product_watch_v1"


def now():
    return datetime.now(UTC).replace(tzinfo=None)


def parse_ranks(raw):
    # 只解析页面明确给出的排名和类目；无法识别的原文仍保留。
    return [{"rank": int(match[1].replace(",", "")), "category": match[2].strip()}
            for match in re.finditer(r"#(\d[\d,]*)\s+in\s+(.+?)(?=\s*\(|\s*#|$)", raw or "")]


async def index_result(db, task, run, result):
    for product in result.products:
        db.add(Observation(run_id=run.id, asin=product.asin, postal_code=result.request.postal_code,
                           observed_at=product.observed_at.astimezone(UTC).replace(tzinfo=None),
                           category_id=task.category_id, keyword=result.request.keyword,
                           title=product.title[:1000], price=product.price, rating=product.rating,
                           review_count=product.review_count, payload=product.model_dump(mode="json")))


def watch_dict(row):
    return {**{key: getattr(row, key) for key in ("id", "asin", "postal_code", "category_id", "enabled",
            "interval_hours", "revision", "paused_reason", "active_task_id", "tier", "managed", "retry_count", "last_error")},
            "next_due": utc_timestamp(row.next_due), "last_success_at": utc_timestamp(row.last_success_at),
            "last_attempt_at": utc_timestamp(row.last_attempt_at)}


def observation_dict(row, watch=None):
    return {**row.payload, "id": row.id, "run_id": row.run_id, "category_id": row.category_id,
            "keyword": row.keyword, "postal_code": row.postal_code, "observed_at": utc_timestamp(row.observed_at),
            "ranks": parse_ranks(row.payload.get("rank_raw")), "watch": watch_dict(watch) if watch else None}


class ProductService:
    def __init__(self, auth, db):
        self.auth, self.db = auth, db

    async def watches(self):
        from .maintenance import MaintenanceService, progress

        maintenance = MaintenanceService(self.auth, self.db)
        policy = await maintenance.row()
        scope = await maintenance.scope()
        successes = await maintenance.successes()
        latest = select(Observation.id, func.row_number().over(
            partition_by=(Observation.asin, Observation.postal_code),
            order_by=(Observation.observed_at.desc(), Observation.id.desc()),
        ).label("position")).subquery()
        observed = select(Observation).join(latest, latest.c.id == Observation.id).where(
            latest.c.position == 1,
        ).subquery()
        snapshot = aliased(Observation, observed)
        rows = (await self.db.execute(select(Watch, snapshot).outerjoin(
            snapshot, (snapshot.asin == Watch.asin) & (snapshot.postal_code == Watch.postal_code),
        ).order_by(Watch.id))).all()
        return [{**watch_dict(watch), "product": observation_dict(product) if product else None,
                 "maintenance": progress(watch, watch.category_id in scope, successes.get((watch.asin, watch.postal_code)), enabled=policy.enabled if policy else True)}
                for watch, product in rows]

    async def save_watch(self, data):
        from .maintenance import MaintenanceService

        await CategoryCRUD(self.db).lock()
        await CategoryService(self.auth, self.db).resolve(data.category_id)
        maintenance = MaintenanceService(self.auth, self.db)
        policy = await maintenance.row()
        if policy and data.category_id not in await maintenance.scope(policy):
            raise CustomException(msg="该类目不在已选定的商品维护范围内", status_code=400)
        desired_hours = policy.focus_hours if policy and policy.enabled else data.interval_hours
        row = await self.db.scalar(select(Watch).where(Watch.asin == data.asin, Watch.postal_code == data.postal_code))
        if data.revision != (row.revision if row else 0):
            raise CustomException(msg="竞品跟踪已被修改，请刷新后重试", status_code=409)
        if row is None:
            row = Watch(asin=data.asin, postal_code=data.postal_code, next_due=now(), owner_id=self.auth.user.id)
            self.db.add(row)
        elif row.interval_hours != desired_hours and row.active_task_id is None:
            # Apply the new interval to the existing completion-based schedule.
            # An overdue shortened schedule becomes due now, without replaying missed periods.
            row.next_due = max(now(), row.next_due + timedelta(hours=desired_hours - row.interval_hours))
        # 修改不会取消正在执行的任务；只有原任务结束后才按新配置派发。
        row.category_id, row.enabled, row.interval_hours = data.category_id, data.enabled, desired_hours
        row.revision = data.revision + 1
        row.owner_id = self.auth.user.id
        row.tier, row.managed = "focus", False
        if policy and policy.enabled:
            row.interval_hours = policy.focus_hours
        if row.paused_reason and data.enabled:
            row.next_due = now()
        row.paused_reason = None
        row.retry_count, row.last_error = 0, None
        await self.db.flush()
        return watch_dict(row)

    async def generate_watch(self):
        from .maintenance import MaintenanceService

        maintenance = MaintenanceService(self.auth, self.db)
        policy = await maintenance.row()
        if policy:
            await maintenance.sync(policy)
        scope = await maintenance.scope(policy) if policy else None
        rows = (await self.db.scalars(select(Watch).where(
            Watch.enabled.is_(True), Watch.paused_reason.is_(None), Watch.active_task_id.is_(None),
            Watch.next_due <= now(),
        ).order_by(case((Watch.tier == "focus", 0), (Watch.tier == "candidate", 1), else_=2), Watch.next_due, Watch.id))).all()
        for watch in rows:
            if policy and (watch.category_id not in scope or not policy.enabled):
                continue
            try:
                node, path = await CategoryService(self.auth, self.db).resolve(watch.category_id)
            except CustomException:
                watch.paused_reason = "跟踪类目不可用，请检查后重新保存"
                continue
            request = CollectionRequest(keyword=f"ASIN {watch.asin}", target_asins=[watch.asin],
                                        postal_code=watch.postal_code, max_products=1, max_pages=1)
            task = Task(direction=node["name"], category_id=node["id"], category_path=path,
                        platform="amazon", country="US", request=request.model_dump(mode="json"),
                        status="queued", origin="maintenance" if watch.managed else "tracking", owner_id=watch.owner_id,
                        created_id=watch.owner_id, updated_id=self.auth.user.id)
            self.db.add(task)
            await self.db.flush()
            watch.active_task_id = task.id
            watch.last_attempt_at = now()
            return task.id
        return None

    async def finish_watch(self, task, result=None):
        watch = await self.db.scalar(select(Watch).where(Watch.active_task_id == task.id))
        if watch:
            watch.active_task_id = None
            from .maintenance import MaintenanceService

            if await MaintenanceService(self.auth, self.db).finish(watch, result):
                return
            period = timedelta(hours=watch.interval_hours)
            next_due = watch.next_due + period
            current = now()
            if next_due <= current:
                next_due += (int((current - next_due) // period) + 1) * period
            watch.next_due = next_due
            if result is None or result.status != "completed" or not result.products or any(
                p.detail_status != "completed" for p in result.products
            ):
                watch.paused_reason = f"跟踪任务 {task.id} 未完整完成，请核对后重新保存"

    async def page(self, search, page_no, page_size):
        from .maintenance import MaintenanceService, progress

        # 先按商品、配送条件确定最新观测，再筛选；不把历史低价错当当前价。
        ranked = select(Observation.id, func.row_number().over(
            partition_by=(Observation.asin, Observation.postal_code),
            order_by=(Observation.observed_at.desc(), Observation.id.desc()),
        ).label("position")).subquery()
        query = select(Observation, Watch).join(ranked, ranked.c.id == Observation.id).outerjoin(
            Watch, (Watch.asin == Observation.asin) & (Watch.postal_code == Observation.postal_code),
        ).where(ranked.c.position == 1)
        if search.category_id is not None or search.keyword:
            membership = select(Observation.asin, Observation.postal_code)
            if search.category_id is not None:
                membership = membership.where(Observation.category_id == search.category_id)
            if search.keyword:
                membership = membership.where(Observation.keyword.contains(search.keyword, autoescape=True))
            member = membership.distinct().subquery()
            query = query.join(member, (member.c.asin == Observation.asin) & (member.c.postal_code == Observation.postal_code))
        if search.text:
            query = query.where(Observation.title.contains(search.text, autoescape=True) | Observation.asin.contains(search.text, autoescape=True))
        if search.postal_code:
            query = query.where(Observation.postal_code == search.postal_code)
        for field, low, high in ((Observation.price, search.price_min, search.price_max),
                                 (Observation.rating, search.rating_min, None),
                                 (Observation.review_count, search.reviews_min, search.reviews_max)):
            if low is not None:
                query = query.where(field >= low)
            if high is not None:
                query = query.where(field <= high)
        if search.watching is not None:
            condition = (Watch.id.is_not(None) & Watch.enabled.is_(True) & (Watch.tier == "focus"))
            query = query.where(condition if search.watching else (Watch.id.is_(None) | Watch.enabled.is_(False) | (Watch.tier != "focus")))
        if search.tier:
            query = query.where(func.coalesce(Watch.tier, "ordinary") == search.tier)
        total = await self.db.scalar(select(func.count()).select_from(query.subquery()))
        rows = (await self.db.execute(query.order_by(Observation.observed_at.desc(), Observation.id.desc())
                 .offset((page_no - 1) * page_size).limit(page_size))).all()
        maintenance = MaintenanceService(self.auth, self.db)
        policy = await maintenance.row()
        scope = await maintenance.scope()
        successes = await maintenance.successes([(row.asin, row.postal_code) for row, _ in rows])
        items = []
        for row, watch in rows:
            items.append({**observation_dict(row, watch), "maintenance": progress(
                watch, (watch.category_id if watch else row.category_id) in scope, successes.get((row.asin, row.postal_code)), enabled=policy.enabled if policy else True)})
        return {"items": items, "total": total,
                "page_no": page_no, "page_size": page_size, "has_next": page_no * page_size < total}

    async def history(self, asin, postal_code, page_no, page_size):
        condition = (Observation.asin == asin) & (Observation.postal_code == postal_code)
        total = await self.db.scalar(select(func.count()).select_from(Observation).where(condition))
        rows = (await self.db.scalars(select(Observation).where(condition).order_by(
            Observation.observed_at.desc(), Observation.id.desc(),
        ).offset((page_no - 1) * page_size).limit(page_size))).all()
        return {"items": [observation_dict(row) for row in rows], "total": total,
                "page_no": page_no, "page_size": page_size, "has_next": page_no * page_size < total}
