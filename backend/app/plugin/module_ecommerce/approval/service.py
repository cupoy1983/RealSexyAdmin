from datetime import UTC, date, datetime, time, timedelta
from decimal import InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import CustomException
from app.plugin.infra.integration.dingtalk_client import DingtalkClient

from .form import purchase_freight_amounts
from .model import ApprovalModel

TEMPLATES = ("成人用款申请", "收款记账凭证", "仓库费用申请", "公司采购申请")
LEGACY_PURCHASE_TEMPLATE = "公司采购专用申请"
SHANGHAI = ZoneInfo("Asia/Shanghai")
EXCLUDED_TYPES = {"RecipientAccountField", "DDAttachment", "DDPhotoField"}


def in_approval_scope(template: str, fields: dict[str, Any]) -> bool:
    if template in {TEMPLATES[3], LEGACY_PURCHASE_TEMPLATE}:
        try:
            return bool(purchase_freight_amounts(fields))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            return False
    return template == TEMPLATES[0] or (
        template in TEMPLATES[1:3] and str(fields.get("所属类目") or "").strip() == "成人类目"
    )


def approval_fields(form: list[dict[str, Any]]) -> dict[str, Any]:
    return {field.get("name") or "": field.get("value") for field in form}

def approval_month(detail: dict[str, Any]) -> tuple[datetime | None, str | None]:
    if detail.get("status") in {"NEW", "RUNNING"}:
        return None, None
    if detail.get("status") != "COMPLETED" or detail.get("result") != "agree":
        raise CustomException(msg="钉钉返回无法识别的审批状态")
    try:
        finished = datetime.fromisoformat(detail["finish_time"])
    except (KeyError, TypeError, ValueError) as exc:
        raise CustomException(msg="已通过审批缺少有效完成时间") from exc
    finished = finished.replace(tzinfo=SHANGHAI) if finished.tzinfo is None else finished.astimezone(SHANGHAI)
    return finished.replace(tzinfo=None), finished.strftime("%Y-%m")


async def sync_approvals(db: AsyncSession, client: DingtalkClient, start: date, end: date) -> dict[str, int]:
    """发现指定发起日期范围内的新单，同时复查库中所有未完成单据。"""
    if start > end or (end - start).days > 89 or end > datetime.now(SHANGHAI).date():
        raise CustomException(msg="同步日期须为不超过 90 天的有效范围，且不能晚于今天")
    start_ms = int(datetime.combine(start, time.min, SHANGHAI).timestamp() * 1000)
    end_ms = min(
        int(datetime.combine(end + timedelta(days=1), time.min, SHANGHAI).timestamp() * 1000) - 1,
        int(datetime.now(UTC).timestamp() * 1000),
    )
    pending = (await db.scalars(select(ApprovalModel).where(ApprovalModel.accounting_month.is_(None)))).all()
    targets = {row.instance_id: row.template_name for row in pending}
    for template in TEMPLATES:
        code = await client.get_approval_template_code(template)
        cursor = 0
        seen_cursors = {cursor}
        while True:
            page = await client.list_approval_instance_ids(
                process_code=code, start_time=start_ms, end_time=end_ms, cursor=cursor,
            )
            targets.update(dict.fromkeys(page.get("list") or [], template))
            next_cursor = page.get("next_cursor")
            if next_cursor in (None, 0, "0", ""):
                break
            cursor = int(next_cursor)
            if cursor in seen_cursors:
                raise CustomException(msg="钉钉审批分页游标重复")
            seen_cursors.add(cursor)

    counts = {"pending": 0, "approved": 0, "excluded": 0}
    for instance_id, template in targets.items():
        detail = await client.read_approval_for_sync(instance_id)
        row = await db.scalar(select(ApprovalModel).where(ApprovalModel.instance_id == instance_id))
        if detail is None or detail.get("status") in {"TERMINATED", "CANCELED", "DELETED"} or (
            detail.get("status") == "COMPLETED" and detail.get("result") == "refuse"
        ):
            if row is not None:
                await db.delete(row)
            counts["excluded"] += 1
            continue
        components = detail.get("form_component_values") or []
        if not in_approval_scope(template, approval_fields(components)):
            counts["excluded"] += 1
            continue
        finished, month = approval_month(detail)
        if row is None:
            row = ApprovalModel(instance_id=instance_id, template_name=template)
            db.add(row)
        row.template_name = TEMPLATES[3] if template == LEGACY_PURCHASE_TEMPLATE else template
        row.finished_at = finished
        row.accounting_month = month
        row.form = [
            {key: item[key] for key in ("id", "name", "component_type", "value") if key in item}
            for item in components
            if item.get("component_type") not in EXCLUDED_TYPES
        ]
        if detail.get("business_id"):
            row.form = [*row.form, {"name": "审批编号", "value": str(detail["business_id"])}]
        counts["approved" if month else "pending"] += 1
    await db.flush()
    return counts
