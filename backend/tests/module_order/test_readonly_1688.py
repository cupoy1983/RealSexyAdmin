import asyncio
from datetime import datetime
from unittest.mock import patch

import pytest

from app.plugin.infra.integration import ali1688_orders


def test_transport_rejects_write_api_before_reading_credentials():
    with pytest.raises(AssertionError):
        ali1688_orders._read("alibaba.trade.fastCreateOrder", {})


def test_list_times_and_detail_website_are_fixed():
    calls = []

    def read(api, body):
        calls.append((api, body))
        return {}

    async def run():
        with patch.object(ali1688_orders, "_read", read):
            await ali1688_orders.detail("990099")
            await ali1688_orders.orders(datetime.fromisoformat("2026-12-08T09:00:00+08:00"), datetime.fromisoformat("2026-12-08T10:00:00+08:00"), 1)
        assert calls[0] == (ali1688_orders.DETAIL, {"webSite": "1688", "orderId": "990099"})
        assert calls[1][0] == ali1688_orders.LIST
        assert calls[1][1]["createStartTime"] == ("20261208" "010000000+0000")
        assert calls[1][1]["pageSize"] == "20"

    asyncio.run(run())
