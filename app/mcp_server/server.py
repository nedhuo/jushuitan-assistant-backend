"""Strict read-only FastMCP server exposing ONLY the 6 contracted tools."""

from __future__ import annotations

from typing import Any, Literal

from fastmcp import FastMCP
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.errors import BadRequestError
from app.jushuitan.gateway import JushuitanGateway
from app.services.archive_service import ArchiveService
from app.services.orders import OrderQueryService
from app.services.supply_service import SupplyService

# Exact contracted set of read-only MCP tools (docs/API_CONTRACT.md §三).
# NEVER register any write/mutation tools or import command services here (AGENTS.md Rule #2).
ALLOWED_MCP_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "check_supply",
        "list_out_of_stock",
        "list_orders",
        "get_order_detail",
        "list_overdue_supplier_orders",
        "list_suppliers_and_warehouses",
    }
)


def create_mcp_server(
    session_factory: sessionmaker[Session],
    settings: Settings,
    gateway: JushuitanGateway | None = None,
) -> FastMCP:
    """Create a strictly read-only FastMCP server bound solely to read-only services."""
    mcp = FastMCP(
        name="jushuitan-assistant-readonly",
        instructions=(
            "聚水潭 ERP 助手只读查询服务。所有货源判定均基于 available = qty - order_lock，"
            "available > 0 为有货；严禁也不支持任何写操作。"
        ),
    )

    supply_service = SupplyService()
    order_query_service = OrderQueryService()
    archive_service = ArchiveService()

    @mcp.tool()
    async def check_supply(
        sku_ids: list[str] | None = None,
        keyword: str | None = None,
        realtime: bool = False,
    ) -> dict[str, Any]:
        """按 SKU 或关键词查有无货源；realtime=True 时仅允许 <= 20 个 sku_ids 回源校准。"""
        with session_factory() as db:
            result = await supply_service.check_supply(
                db,
                settings,
                sku_ids=sku_ids,
                keyword=keyword,
                realtime=realtime,
                gateway=gateway,
            )
            return result.model_dump(mode="json")

    @mcp.tool()
    def list_out_of_stock(
        mode: Literal["out_of_stock", "low_stock"] = "out_of_stock",
        limit: int = 50,
    ) -> dict[str, Any]:
        """列出缺货（available <= 0）或低库存（0 < available <= threshold）SKU，limit 上限 200。"""
        with session_factory() as db:
            result = supply_service.list_out_of_stock(
                db,
                settings,
                mode=mode,
                limit=limit,
            )
            return result.model_dump(mode="json")

    @mcp.tool()
    def list_orders(
        status: Literal["WaitConfirm", "Question", "WaitOuterSent", "Sent"] | None = None,
        sku_id: str | None = None,
        hours: int | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        """按状态、SKU 或最近小时数筛选订单，并附带逐行实时货源核验状态，limit 上限 100。"""
        if limit < 1 or limit > 100:
            raise BadRequestError("limit 必须在 1 到 100 之间")
        with session_factory() as db:
            page = order_query_service.list_orders(
                db,
                settings,
                status=status,
                sku_id=sku_id,
                hours=hours,
                page=1,
                page_size=limit,
            )
            return {
                "total": page.total,
                "items": [item.model_dump(mode="json") for item in page.items],
            }

    @mcp.tool()
    def get_order_detail(
        o_id: int | None = None,
        so_id: str | None = None,
    ) -> dict[str, Any]:
        """按内部单号 o_id 或线上单号 so_id（二选一必填）查询订单完整明细与货源核验。"""
        with session_factory() as db:
            detail = order_query_service.get_order_detail(
                db,
                settings,
                o_id=o_id,
                so_id=so_id,
            )
            return detail.model_dump(mode="json")

    @mcp.tool()
    def list_overdue_supplier_orders(
        overdue_hours: int | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """查询等供销商发货（WaitOuterSent）且超过阈值的超时风险订单清单。"""
        with session_factory() as db:
            result = order_query_service.list_overdue_supplier_orders(
                db,
                settings,
                overdue_hours=overdue_hours,
                limit=limit,
            )
            return {
                "overdue_hours": result["overdue_hours"],
                "total": result["total"],
                "items": [item.model_dump(mode="json") for item in result["items"]],
            }

    @mcp.tool()
    def list_suppliers_and_warehouses() -> dict[str, Any]:
        """查询本地缓存的已绑定上游供销商与仓库/分仓列表。"""
        with session_factory() as db:
            return archive_service.get_suppliers_and_warehouses(db)

    return mcp
