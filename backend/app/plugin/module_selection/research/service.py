import hashlib
import json
import os
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.base_schema import AuthSchema
from app.core.exceptions import CustomException
from app.plugin.module_selection.category.crud import CategoryCRUD
from app.plugin.module_selection.category.model import CategoryModel
from app.plugin.module_selection.category.service import CategoryService
from app.plugin.module_selection.collection.schema import CollectionRequest, CollectionResult

from .crud import ResearchCRUD, task_dict, utc_timestamp
from .model import ResearchRunModel, ResearchTaskModel
from .plan import FEATURE, PlanService
from .products import WATCH_FEATURE, ProductService, index_result
from .schema import ClaimSchema, ResearchCreateSchema

LEASE_SECONDS = 300
RESULT_RECOVERY_GRACE = timedelta(seconds=60)


def utcnow() -> datetime:
    """租约时间统一存 UTC 无时区值，避免 MySQL 与 SQLite 往返差异。"""
    return datetime.now(UTC).replace(tzinfo=None)


def conflict(message: str) -> CustomException:
    return CustomException(msg=message, status_code=409)


class ResearchService:
    def __init__(self, auth: AuthSchema, db: AsyncSession):
        self.auth, self.db = auth, db
        self.crud = ResearchCRUD(db)

    async def task(self, task_id: int) -> ResearchTaskModel:
        row = await self.db.scalar(select(ResearchTaskModel).where(
            ResearchTaskModel.id == task_id, ResearchTaskModel.is_deleted.is_(False),
        ).execution_options(populate_existing=True))
        if row is None:
            raise CustomException(msg="研究任务不存在", status_code=404)
        return row

    async def create(self, data: ResearchCreateSchema) -> dict:
        if data.target_asins:
            raise CustomException(msg="请通过竞品跟踪创建详情任务", status_code=400)
        node, path = await CategoryService(self.auth, self.db).resolve(data.category_id)
        keyword = data.keyword or node["search_keyword"]
        if not keyword:
            raise CustomException(msg="请填写搜索关键词，或先在所选类目中配置默认关键词", status_code=400)
        request = CollectionRequest.model_validate({**data.model_dump(), "keyword": keyword})
        row = ResearchTaskModel(
            direction=node["name"], category_id=node["id"], category_path=path,
            platform=data.platform, country=data.country, request=request.model_dump(mode="json"),
            status="queued", owner_id=self.auth.user.id,
            created_id=self.auth.user.id, updated_id=self.auth.user.id,
        )
        self.db.add(row)
        await self.db.flush()
        if not node["search_keyword"]:
            # 与任务共用请求事务；只有原本为空时才回填，单次关键词不覆盖已有默认值。
            await self.db.execute(update(CategoryModel).where(
                CategoryModel.id == node["id"],
                or_(CategoryModel.search_keyword.is_(None), CategoryModel.search_keyword == ""),
            ).values(search_keyword=keyword, search_keywords=[keyword], updated_id=self.auth.user.id))
        return task_dict(row)

    async def detail(self, task_id: int) -> dict:
        row = await self.task(task_id)
        runs = await self.crud.runs(task_id)
        return {**task_dict(row), "runs": [{
            "id": run.id, "status": run.status, "worker_id": run.created_id,
            "dispatch_state": run.dispatch_state,
            "created_time": utc_timestamp(run.created_time), "lease_until": utc_timestamp(run.lease_until),
            "lease_expired": run.status == "running" and run.lease_until < utcnow(),
            "result": run.result,
        } for run in runs]}

    async def claim(self, capabilities: ClaimSchema | None = None, *, dispatched: bool = False) -> dict | None:
        capabilities = capabilities or ClaimSchema()
        if "amazon" not in capabilities.sources or "amazon:US" not in capabilities.markets:
            return None
        await CategoryCRUD(self.db).lock()
        if not dispatched and os.environ.get("SELECTION_DISPATCH_CREDENTIALS_FILE"):
            return None
        if FEATURE in capabilities.features:
            await PlanService(self.auth, self.db).release_expired(utcnow() - RESULT_RECOVERY_GRACE)
        # 先选最早任务，再用条件更新争用；不依赖 SQLite 不支持的 SKIP LOCKED。
        rows = (await self.db.scalars(select(ResearchTaskModel).where(
            ResearchTaskModel.status == "queued", ResearchTaskModel.is_deleted.is_(False),
            ResearchTaskModel.platform == "amazon", ResearchTaskModel.country == "US",
        ).order_by(case((ResearchTaskModel.origin == "manual", 0), else_=1), ResearchTaskModel.id))).all()
        if dispatched and any(row.origin == "automatic" for row in rows):
            plan = PlanService(self.auth, self.db)
            if plan.resting(await plan.row()):
                rows = [row for row in rows if row.origin != "automatic"]
        ids = [row.id for row in rows if (
            WATCH_FEATURE in capabilities.features if row.request.get("target_asins") else
            FEATURE in capabilities.features or (
                row.origin == "manual" and not row.request.get("exclude_product_ids") and row.request.get("start_page", 1) == 1
            )
        )]
        if not ids:
            # 上一非手动任务是跟踪时，优先发现；反之优先到期跟踪，避免一侧饿死。
            last = await self.db.scalar(select(ResearchTaskModel.origin).where(
                ResearchTaskModel.origin.in_(["automatic", "tracking", "maintenance"]), ResearchTaskModel.is_deleted.is_(False),
            ).order_by(ResearchTaskModel.id.desc()).limit(1))
            generators = []
            if WATCH_FEATURE in capabilities.features:
                generators.append(ProductService(self.auth, self.db).generate_watch)
            if FEATURE in capabilities.features:
                generators.append(PlanService(self.auth, self.db).generate)
            if last in {"tracking", "maintenance"}:
                generators.reverse()
            for generate in generators:
                generated = await generate()
                if generated:
                    ids = [generated]
                    break
        for task_id in ids:
            changed = await self.db.execute(update(ResearchTaskModel).where(
                ResearchTaskModel.id == task_id, ResearchTaskModel.status == "queued",
            ).values(status="running", updated_id=self.auth.user.id))
            if changed.rowcount != 1:
                continue
            token = secrets.token_urlsafe(32)
            run = ResearchRunModel(
                task_id=task_id, status="running", lease_hash=hashlib.sha256(token.encode()).hexdigest(),
                lease_until=utcnow() + timedelta(seconds=LEASE_SECONDS),
                created_id=self.auth.user.id, updated_id=self.auth.user.id,
                dispatch_state="pending" if dispatched else None,
            )
            self.db.add(run)
            await self.db.flush()
            row = await self.task(task_id)
            row.active_run_id = run.id
            await self.db.flush()
            return {"task_id": task_id, "run_id": run.id, "token": token,
                    "lease_seconds": LEASE_SECONDS, "request": row.request,
                    "platform": row.platform, "country": row.country, "data_source": "amazon", "protocol_version": 2}
        return None

    async def lease(self, task_id: int, run_id: int, token: str, *, for_update: bool = False) -> ResearchRunModel:
        query = select(ResearchRunModel).where(
            ResearchRunModel.id == run_id, ResearchRunModel.task_id == task_id,
        ).execution_options(populate_existing=True)
        if for_update:
            query = query.with_for_update()
        run = await self.db.scalar(query)
        if run is None or run.dispatch_state is not None or run.created_id != self.auth.user.id or not secrets.compare_digest(
            run.lease_hash, hashlib.sha256(token.encode()).hexdigest(),
        ):
            raise conflict("执行批次或领取凭据不匹配")
        return run

    async def heartbeat(self, task_id: int, run_id: int, token: str) -> None:
        # Regular heartbeat and verification frames can arrive concurrently.
        # Lock before reading to avoid MariaDB's stale-snapshot write error.
        run = await self.lease(task_id, run_id, token, for_update=True)
        row = await self.task(task_id)
        if run.status != "running" or row.status != "running" or row.active_run_id != run.id:
            raise conflict("执行批次已结束或失效")
        changed = await self.db.execute(update(ResearchRunModel).where(
            ResearchRunModel.id == run_id, ResearchRunModel.status == "running",
            ResearchRunModel.lease_until >= utcnow(),
        ).values(lease_until=utcnow() + timedelta(seconds=LEASE_SECONDS)))
        if changed.rowcount != 1:
            raise conflict("领取租约已过期，请人工重试任务")

    async def submit(self, task_id: int, run_id: int, token: str, result: CollectionResult) -> dict:
        await CategoryCRUD(self.db).lock()
        run = await self.lease(task_id, run_id, token)
        return await self._save_result(await self.task(task_id), run, result)

    async def _save_result(self, row, run, result):
        """Persist a verified run under the category lock held by the caller."""
        task_id, run_id = row.id, run.id
        payload = result.model_dump(mode="json")
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if run.result_hash:
            # 新增公共字段不改变已落库历史；旧协议规范化后仍可幂等回传。
            equivalent = run.result is not None and CollectionResult.model_validate(run.result).model_dump(mode="json") == payload
            if run.result_hash != digest and not equivalent:
                raise conflict("该执行批次已有不同结果，不能覆盖")
            return {"run_id": run.id, "status": run.status, "replayed": True}
        self.validate_result(row, result)
        expired = run.lease_until < utcnow()
        if run.status != "running" or (expired and run.dispatch_state is None and not self.can_recover_result(row, run, result)):
            raise conflict("执行批次已失效，结果保留在采集端，请人工确认")
        # 条件更新先锁住任务；取消、重试、重复回传只能有一个成功。
        changed = await self.db.execute(update(ResearchTaskModel).where(
            ResearchTaskModel.id == task_id, ResearchTaskModel.status == "running",
            ResearchTaskModel.active_run_id == run_id,
        ).values(status=result.status, updated_id=self.auth.user.id))
        if changed.rowcount != 1:
            raise conflict("执行批次已失效，结果保留在采集端，请人工确认")
        run.status, run.result, run.result_hash = result.status, payload, digest
        run.updated_id = self.auth.user.id
        await index_result(self.db, row, run, result)
        if row.origin in {"tracking", "maintenance"}:
            await ProductService(self.auth, self.db).finish_watch(row, result)
        else:
            await PlanService(self.auth, self.db).accept(row, result, dispatched=run.dispatch_state is not None)
        await self.db.flush()
        return {"run_id": run.id, "status": run.status, "replayed": False}

    @staticmethod
    def can_recover_result(row, run, result) -> bool:
        # Only a result already completed under its original lease may be replayed.
        # Superseded or cancelled runs still fail the conditional task update.
        if row.origin not in {"automatic", "maintenance", "tracking"}:
            return False
        started = result.started_at.astimezone(UTC).replace(tzinfo=None)
        finished = result.finished_at.astimezone(UTC).replace(tzinfo=None)
        return run.created_time - timedelta(seconds=5) <= started <= finished <= run.lease_until

    @staticmethod
    def validate_result(row: ResearchTaskModel, result: CollectionResult) -> None:
        if result.request.model_dump(mode="json") != CollectionRequest.model_validate(row.request).model_dump(mode="json"):
            raise conflict("回传研究条件与领取任务不一致")
        if len(result.products) > result.request.max_products or len({p.asin for p in result.products}) != len(result.products):
            raise conflict("商品数量超限或同批商品标识重复")
        if any(product.asin in result.request.exclude_product_ids for product in result.products):
            raise conflict("续采结果包含已排除商品")
        if result.request.target_asins:
            if any(p.asin not in result.request.target_asins for p in result.products):
                raise conflict("跟踪结果包含非目标商品")
            if result.status == "completed" and (
                {p.asin for p in result.products} != set(result.request.target_asins)
                or any(p.detail_status != "completed" for p in result.products)
            ):
                raise conflict("跟踪完成结果须包含全部目标商品的有效详情")
        if row.origin == "automatic" and result.status == "completed" and (
            result.next_page is None or result.pages_collected < 1 or not
            result.request.start_page <= result.next_page <= result.request.start_page + result.pages_collected
        ):
            raise conflict("自动批次缺少有效的分页续采位置")
        if result.finished_at is None or result.finished_at.tzinfo is None or result.started_at.tzinfo is None:
            raise conflict("结果必须包含带时区的开始及完成时间")
        if result.finished_at < result.started_at or not 0 <= result.pages_collected <= result.request.max_pages:
            raise conflict("批次时间或页数无效")
        for product in result.products:
            if product.data_source != "amazon" or any(metric.source != "amazon" or metric.kind not in {"purchase_hint", "rank"} for metric in product.metrics):
                raise conflict("当前任务仅接受 Amazon 页面来源")
            if product.observed_at.tzinfo is None or not result.started_at <= product.observed_at <= result.finished_at:
                raise conflict("商品观测时间必须带时区且位于批次采集时间内")
            if product.price is not None and (not product.price.is_finite() or product.price < 0 or product.currency != "USD"):
                raise conflict("美国站商品报价必须是有效的非负美元金额")
            if product.url != f"https://www.amazon.com/dp/{product.asin}":
                raise conflict("商品链接与平台标识不匹配")
        if result.products and not result.delivery_verified:
            raise conflict("带商品的结果必须确认配送地区")
        if result.status == "completed" and not result.delivery_verified:
            raise conflict("完成批次必须确认配送地区")

    async def transition(self, task_id: int, action: str) -> dict:
        await CategoryCRUD(self.db).lock()
        row = await self.task(task_id)
        if action == "retry" and row.origin in {"tracking", "maintenance"}:
            raise conflict("跟踪任务请通过重新保存跟踪配置恢复，历史任务不重新排队")
        previous_status, previous_run = row.status, row.active_run_id
        runs = await self.crud.runs(task_id)
        active = next((run for run in runs if run.id == row.active_run_id), None)
        if action == "retry":
            if row.status == "queued" or (
                row.status == "running" and active and (active.dispatch_state is not None or active.lease_until >= utcnow())
            ):
                raise conflict("任务正在等待或执行，请勿重复启动")
            if row.category_id is None:
                raise conflict("历史任务尚未关联类目，请选择类目新建任务")
            await CategoryService(self.auth, self.db).resolve(row.category_id)
            target = "queued"
        else:
            if row.status not in {"queued", "running"}:
                raise conflict("只有等待或执行中的任务可以取消")
            target = "cancelled"
        changed = await self.db.execute(update(ResearchTaskModel).where(
            ResearchTaskModel.id == task_id, ResearchTaskModel.status == previous_status,
            ResearchTaskModel.active_run_id == previous_run,
        ).values(status=target, active_run_id=None, updated_id=self.auth.user.id))
        if changed.rowcount != 1:
            raise conflict("任务状态已变化，请刷新")
        if active and active.status == "running":
            active.status = "expired" if action == "retry" else "cancelled"
            active.updated_id = self.auth.user.id
        if action == "cancel" and row.origin in {"tracking", "maintenance"}:
            await ProductService(self.auth, self.db).finish_watch(row)
        if action == "cancel":
            await PlanService(self.auth, self.db).cancel_automatic(row)
        await self.db.flush()
        return task_dict(await self.task(task_id))
