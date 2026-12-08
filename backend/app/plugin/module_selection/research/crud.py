from datetime import UTC

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.base_schema import PageResultSchema

from .model import ResearchRunModel, ResearchTaskModel
from .schema import ResearchQuerySchema


class ResearchCRUD:
    """团队共享研究数据；操作权限在控制器统一检查。"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def page(self, page_no: int, page_size: int, search: ResearchQuerySchema) -> PageResultSchema:
        filters = [ResearchTaskModel.is_deleted.is_(False)]
        if search.keyword:
            filters.append(ResearchTaskModel.direction.contains(search.keyword, autoescape=True))
        if search.status:
            filters.append(ResearchTaskModel.status == search.status)
        if search.category_id:
            filters.append(ResearchTaskModel.category_id == search.category_id)
        total = await self.db.scalar(select(func.count()).select_from(ResearchTaskModel).where(*filters))
        rows = (await self.db.scalars(select(ResearchTaskModel).where(*filters).order_by(
            ResearchTaskModel.id.desc(),
        ).offset((page_no - 1) * page_size).limit(page_size))).all()
        return PageResultSchema(
            page_no=page_no, page_size=page_size, total=total or 0,
            has_next=page_no * page_size < (total or 0), items=[task_dict(row) for row in rows],
        )

    async def runs(self, task_id: int) -> list[ResearchRunModel]:
        return list((await self.db.scalars(select(ResearchRunModel).where(
            ResearchRunModel.task_id == task_id,
        ).order_by(ResearchRunModel.id.desc()))).all())


def utc_timestamp(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def task_dict(row: ResearchTaskModel) -> dict:
    result = {key: getattr(row, key) for key in (
        "id", "direction", "category_id", "category_path", "platform", "country", "request", "status", "owner_id",
        "active_run_id", "created_id", "updated_id", "created_time", "updated_time", "origin", "plan_day",
    )}
    for key in ("created_time", "updated_time"):
        result[key] = utc_timestamp(result[key])
    return result
