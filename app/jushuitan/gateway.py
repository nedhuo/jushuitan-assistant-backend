"""Read-only business-named Jushuitan Open API gateway methods."""

from __future__ import annotations

from typing import Any

from app.jushuitan.client import JushuitanClient


class JushuitanGateway:
    """High-level read-only Jushuitan Open Platform gateway built on JushuitanClient."""

    def __init__(self, client: JushuitanClient) -> None:
        self._client = client

    async def query_shops(
        self,
        *,
        page_index: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        """Query bound ERP shops (/open/shops/query)."""
        return await self._client.post(
            "/open/shops/query",
            {"page_index": page_index, "page_size": page_size},
            retryable=True,
        )

    async def query_warehouses(
        self,
        *,
        page_index: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        """Query ERP warehouses/sub-warehouses (/open/wms/partner/query)."""
        return await self._client.post(
            "/open/wms/partner/query",
            {"page_index": page_index, "page_size": page_size},
            retryable=True,
        )

    async def query_logistics_companies(
        self,
        *,
        page_index: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        """Query ERP logistics companies (/open/logisticscompany/query)."""
        return await self._client.post(
            "/open/logisticscompany/query",
            {"page_index": page_index, "page_size": page_size},
            retryable=True,
        )

    async def query_suppliers(
        self,
        *,
        page_index: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        """Query bound upstream distribution suppliers."""
        return await self._client.post(
            "/open/api/drp/inneropen/partner/channel/querymysupplier",
            {"page_index": page_index, "page_size": page_size},
            retryable=True,
        )

    async def query_skus(
        self,
        *,
        modified_begin: str | None = None,
        modified_end: str | None = None,
        sku_ids: list[str] | None = None,
        page_index: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        """Query SKU master records (/open/sku/query)."""
        biz: dict[str, Any] = {
            "page_index": page_index,
            "page_size": page_size,
        }
        if modified_begin is not None:
            biz["modified_begin"] = modified_begin
        if modified_end is not None:
            biz["modified_end"] = modified_end
        if sku_ids:
            biz["sku_ids"] = ",".join(sku_ids)
        return await self._client.post("/open/sku/query", biz, retryable=True)

    async def query_inventory(
        self,
        *,
        sku_ids: list[str] | None = None,
        modified_begin: str | None = None,
        modified_end: str | None = None,
        page_index: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        """Query aggregated SKU inventory (/open/inventory/query).

        Strictly omits ``wms_co_id`` per PRD §3.1 so Jushuitan returns aggregated stock.
        """
        biz: dict[str, Any] = {
            "page_index": page_index,
            "page_size": page_size,
        }
        if sku_ids:
            biz["sku_ids"] = ",".join(sku_ids)
        if modified_begin is not None:
            biz["modified_begin"] = modified_begin
        if modified_end is not None:
            biz["modified_end"] = modified_end
        return await self._client.post("/open/inventory/query", biz, retryable=True)

    async def query_orders(
        self,
        *,
        modified_begin: str | None = None,
        modified_end: str | None = None,
        status: str | None = None,
        o_ids: list[int] | None = None,
        so_ids: list[str] | None = None,
        page_index: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        """Query orders (/open/orders/single/query)."""
        biz: dict[str, Any] = {
            "page_index": page_index,
            "page_size": page_size,
        }
        if modified_begin is not None:
            biz["modified_begin"] = modified_begin
        if modified_end is not None:
            biz["modified_end"] = modified_end
        if status is not None:
            biz["status"] = status
        if o_ids:
            biz["o_ids"] = list(o_ids)
        if so_ids:
            biz["so_ids"] = list(so_ids)
        return await self._client.post("/open/orders/single/query", biz, retryable=True)
