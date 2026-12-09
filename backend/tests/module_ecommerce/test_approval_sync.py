from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.plugin.module_ecommerce.approval.model import ApprovalModel
from app.plugin.module_ecommerce.approval.service import TEMPLATES, sync_approvals


class ApprovalClient:
    discover = True
    status = "RUNNING"

    async def get_approval_template_code(self, name):
        return name

    async def list_approval_instance_ids(self, *, process_code, **kwargs):
        return {"list": ["old-approval"] if self.discover and process_code == TEMPLATES[0] else []}

    async def read_approval_for_sync(self, instance_id):
        if self.status == "DELETED":
            return None
        return {
            "status": self.status,
            "result": "agree" if self.status == "COMPLETED" else "refuse",
            "finish_time": "2026-08-01T00:15:00+08:00",
            "form_component_values": [{"name": "金额", "value": "10.00"}],
        }


@pytest.mark.asyncio
async def test_pending_approval_survives_month_boundary_and_is_updated_once():
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(ApprovalModel.__table__.create)
        async with async_sessionmaker(engine)() as db, db.begin():
            client = ApprovalClient()
            july = date(2026, 7, 31)
            august = date(2026, 8, 1)
            assert (await sync_approvals(db, client, july, july))["pending"] == 1
            client.discover = False
            client.status = "COMPLETED"
            assert (await sync_approvals(db, client, august, august))["approved"] == 1
            assert (await sync_approvals(db, client, august, august))["approved"] == 0
            rows = (await db.scalars(select(ApprovalModel))).all()
            assert [row.accounting_month for row in rows] == ["2026-08"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["DELETED", "TERMINATED", "REFUSED"])
async def test_terminal_approval_is_removed(terminal):
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(ApprovalModel.__table__.create)
        async with async_sessionmaker(engine)() as db, db.begin():
            client = ApprovalClient()
            day = date(2026, 7, 31)
            await sync_approvals(db, client, day, day)
            client.discover = False
            if terminal == "REFUSED":
                async def refused(instance_id):
                    return {"status": "COMPLETED", "result": "refuse"}

                client.read_approval_for_sync = refused
            else:
                client.status = terminal
            assert (await sync_approvals(db, client, day, day))["excluded"] == 1
            assert await db.scalar(select(ApprovalModel)) is None
    finally:
        await engine.dispose()


def test_approval_sync_route_registered(test_client, auth_headers):
    response = test_client.post("/ecommerce/approval/sync", headers=auth_headers)
    assert response.status_code == 422
