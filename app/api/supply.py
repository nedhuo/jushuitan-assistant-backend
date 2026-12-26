"""Supply and inventory read/refresh REST endpoints (/api/v1/supply/*)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import VIEWER_PLUS, get_app_settings, get_jst_gateway, require_roles
from app.config import Settings
from app.db.session import get_db
from app.jushuitan.gateway import JushuitanGateway
from app.schemas.common import PaginatedResponse
from app.schemas.supply import StockStatusFilter, SupplySkuDetail, SupplySkuItem
from app.services.supply_service import SupplyService

router = APIRouter(prefix="/api/v1/supply", tags=["supply"])
supply_service = SupplyService()


@router.get(
    "/skus",
    response_model=PaginatedResponse[SupplySkuItem],
    dependencies=[Depends(require_roles(*VIEWER_PLUS))],
)
def list_supply_skus(
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    keyword: str | None = None,
    stock_status: StockStatusFilter = "all",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> PaginatedResponse[SupplySkuItem]:
    """List paginated SKUs with evaluated availability from local cache."""
    return supply_service.list_skus(
        db,
        settings,
        keyword=keyword,
        stock_status=stock_status,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/skus/{sku_id}",
    response_model=SupplySkuDetail,
    dependencies=[Depends(require_roles(*VIEWER_PLUS))],
)
def get_supply_sku_detail(
    sku_id: str,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> SupplySkuDetail:
    """Return SKU supply details and related unshipped orders."""
    return supply_service.get_sku_detail(db, settings, sku_id)


@router.post(
    "/skus/{sku_id}/refresh",
    response_model=SupplySkuItem,
    dependencies=[Depends(require_roles(*VIEWER_PLUS))],
)
async def refresh_supply_sku(
    sku_id: str,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    gateway: Annotated[JushuitanGateway, Depends(get_jst_gateway)],
) -> SupplySkuItem:
    """Fetch live inventory for a single SKU from Jushuitan and update local cache."""
    return await supply_service.refresh_sku_inventory(db, settings, sku_id, gateway)
