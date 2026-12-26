"""Tests for strictly read-only MCP server, Bearer auth isolation, and /healthz."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db.base import Base, create_db_engine
from app.db.session import create_session_factory
from app.dev_seed import seed_dev_data
from app.main import create_app
from app.mcp_server.server import ALLOWED_MCP_TOOL_NAMES


class FakeInventoryGateway:
    """Minimal async gateway stub for check_supply(realtime=True)."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def query_inventory(
        self,
        *,
        sku_ids: list[str] | None = None,
        modified_begin: str | None = None,
        modified_end: str | None = None,
        page_index: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        self.calls.append(list(sku_ids or []))
        return {
            "has_next": False,
            "inventorys": [
                {
                    "sku_id": "SKU-1001-BLK-L",
                    "qty": 50,
                    "order_lock": 2,
                    "modified": "2026-12-26 18:00:00",
                }
            ],
        }


def _build_test_app(
    *,
    mcp_api_key: str = "test-mcp-readonly-secret",
    gateway: Any = None,
):
    settings = Settings(
        app_env="dev",
        database_url="sqlite:///:memory:",
        mcp_api_key=mcp_api_key,
        scheduler_enabled=False,
        dev_mock_mode=False,
    )
    engine = create_db_engine(settings.database_url)
    Base.metadata.create_all(bind=engine)
    session_factory = create_session_factory(engine)
    with session_factory() as db:
        seed_dev_data(db, settings)
    app = create_app(
        settings=settings,
        session_factory=session_factory,
        gateway=gateway,
        start_scheduler=False,
    )
    return app, session_factory, settings


def _extract_mcp_result(raw: Any) -> dict[str, Any]:
    """Extract dict payload from FastMCP 4.x ToolResult."""
    if isinstance(raw, dict):
        return raw
    if hasattr(raw, "structured_content") and raw.structured_content is not None:
        sc = raw.structured_content
        if isinstance(sc, dict) and "result" in sc and len(sc) == 1:
            return sc["result"]
        if isinstance(sc, dict):
            return sc
    if hasattr(raw, "content") and raw.content:
        text_content = raw.content[0].text
        return json.loads(text_content)
    raise AssertionError(f"Unexpected ToolResult format: {raw!r}")


def test_healthz_endpoint() -> None:
    app, _, _ = _build_test_app()
    with TestClient(app) as client:
        resp = client.get("/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["database"] == "ok"
    assert body["app_env"] == "dev"
    assert "+08:00" in body["timestamp"]


async def test_mcp_exposes_only_six_readonly_tools() -> None:
    app, _, _ = _build_test_app()
    tools = await app.state.mcp_server.list_tools()
    tool_names = {tool.name for tool in tools}
    assert tool_names == ALLOWED_MCP_TOOL_NAMES
    assert len(tool_names) == 6


async def test_mcp_http_auth_enforcement_and_streamable_http() -> None:
    app, _, _ = _build_test_app(mcp_api_key="super-secret-mcp-key")
    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "1.0"},
        },
    }
    headers_base = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Missing Authorization header -> 401
            r_missing = await client.post("/mcp/", json=init_payload, headers=headers_base)
            assert r_missing.status_code == 401
            assert r_missing.json()["code"] == "UNAUTHORIZED"

            # Wrong key -> 401
            r_wrong = await client.post(
                "/mcp/",
                json=init_payload,
                headers={**headers_base, "Authorization": "Bearer wrong-key"},
            )
            assert r_wrong.status_code == 401
            assert r_wrong.json()["code"] == "UNAUTHORIZED"

            # Valid MCP_API_KEY -> 200 OK
            r_ok = await client.post(
                "/mcp/",
                json=init_payload,
                headers={**headers_base, "Authorization": "Bearer super-secret-mcp-key"},
            )
            assert r_ok.status_code == 200

            # List tools via Streamable HTTP
            list_payload = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
            r_list = await client.post(
                "/mcp/",
                json=list_payload,
                headers={**headers_base, "Authorization": "Bearer super-secret-mcp-key"},
            )
            assert r_list.status_code == 200
            raw_text = r_list.text
            for name in ALLOWED_MCP_TOOL_NAMES:
                assert name in raw_text


async def test_all_six_mcp_tools_behavior_and_guards() -> None:
    fake_gw = FakeInventoryGateway()
    app, _, _ = _build_test_app(gateway=fake_gw)
    mcp = app.state.mcp_server

    # 1. check_supply (cache by keyword)
    res1 = _extract_mcp_result(await mcp.call_tool("check_supply", {"keyword": "纯棉"}))
    assert "items" in res1 and "checked_at" in res1
    assert any(
        item["sku_id"] == "SKU-1001-BLK-L" and item["in_stock"] is True
        for item in res1["items"]
    )

    # 1b. check_supply (realtime <= 20 updates cache)
    res1_rt = _extract_mcp_result(
        await mcp.call_tool(
            "check_supply",
            {"sku_ids": ["SKU-1001-BLK-L"], "realtime": True},
        )
    )
    assert len(fake_gw.calls) == 1
    assert res1_rt["items"][0]["available"] == 48  # 50 - 2

    # 1c. check_supply (realtime > 20 rejected)
    with pytest.raises(Exception, match="20"):
        await mcp.call_tool(
            "check_supply",
            {"sku_ids": [f"SKU-{i}" for i in range(21)], "realtime": True},
        )

    # 2. list_out_of_stock (both modes + limit guard)
    res2_oos = _extract_mcp_result(
        await mcp.call_tool("list_out_of_stock", {"mode": "out_of_stock", "limit": 50})
    )
    assert res2_oos["mode"] == "out_of_stock"
    assert res2_oos["total"] >= 2
    assert all(item["in_stock"] is False for item in res2_oos["items"])

    res2_low = _extract_mcp_result(
        await mcp.call_tool("list_out_of_stock", {"mode": "low_stock", "limit": 50})
    )
    assert res2_low["mode"] == "low_stock"
    assert res2_low["total"] >= 1
    assert all(item["low_stock"] is True for item in res2_low["items"])

    with pytest.raises(Exception, match="200"):
        await mcp.call_tool("list_out_of_stock", {"limit": 201})

    # 3. list_orders (status filter + limit guard)
    res3 = _extract_mcp_result(
        await mcp.call_tool("list_orders", {"status": "WaitConfirm", "limit": 30})
    )
    assert res3["total"] >= 2
    assert all(order["status"] == "WaitConfirm" for order in res3["items"])
    with pytest.raises(Exception, match="100"):
        await mcp.call_tool("list_orders", {"limit": 101})

    # 4. get_order_detail (by o_id, by so_id, missing both rejected)
    first_order = res3["items"][0]
    res4_oid = _extract_mcp_result(
        await mcp.call_tool("get_order_detail", {"o_id": first_order["o_id"]})
    )
    assert res4_oid["o_id"] == first_order["o_id"]
    assert len(res4_oid["items"]) >= 1

    res4_soid = _extract_mcp_result(
        await mcp.call_tool("get_order_detail", {"so_id": first_order["so_id"]})
    )
    assert res4_soid["so_id"] == first_order["so_id"]

    with pytest.raises(Exception, match="o_id|so_id"):
        await mcp.call_tool("get_order_detail", {})

    # 5. list_overdue_supplier_orders
    res5 = _extract_mcp_result(await mcp.call_tool("list_overdue_supplier_orders", {}))
    assert res5["overdue_hours"] == 24
    assert res5["total"] >= 1
    assert all(
        order["status"] == "WaitOuterSent" and order["is_overdue"] is True
        for order in res5["items"]
    )

    # 6. list_suppliers_and_warehouses
    res6 = _extract_mcp_result(await mcp.call_tool("list_suppliers_and_warehouses", {}))
    assert len(res6["suppliers"]) >= 1
    assert len(res6["warehouses"]) >= 1
    assert res6["synced_at"] is not None
