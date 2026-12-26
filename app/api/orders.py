"""Order read/refresh REST endpoints (/api/v1/orders/*)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import VIEWER_PLUS, get_app_settings, get_jst_gateway, require_roles
from app.config import Settings
from app.db.session import get_db
from app.jushuitan.gateway import JushuitanGateway
from app.schemas.common import PaginatedResponse
from app.schemas.order import OrderDetail, OrderStatusLiteral, OrderSummary
from app.services.order_service import OrderService

router = APIRouter(prefix="/api/v1/orders", tags=["orders"])
order_service = OrderService()


@router.get(
    "",
    response_model=PaginatedResponse[OrderSummary],
    dependencies=[Depends(require_roles(*VIEWER_PLUS))],
)
def list_orders(
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    status: OrderStatusLiteral | None = None,
    keyword: str | None = None,
    only_overdue: bool = False,
    only_shortage: bool = False,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> PaginatedResponse[OrderSummary]:
    """List paginated orders with line-item supply evaluation and overdue flags."""
    return order_service.list_orders(
        db,
        settings,
        status=status,
        keyword=keyword,
        only_overdue=only_overdue,
        only_shortage=only_shortage,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/{o_id}",
    response_model=OrderDetail,
    dependencies=[Depends(require_roles(*VIEWER_PLUS))],
)
def get_order_detail(
    o_id: int,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> OrderDetail:
    """Return full order details with per-line supply evaluation."""
    return order_service.get_order_detail(db, settings, o_id=o_id)


@router.post(
    "/{o_id}/refresh",
    response_model=OrderDetail,
    dependencies=[Depends(require_roles(*VIEWER_PLUS))],
)
async def refresh_order(
    o_id: int,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    gateway: Annotated[JushuitanGateway, Depends(get_jst_gateway)],
) -> OrderDetail:
    """Fetch live order state from Jushuitan, update local cache, and return details."""
    return await order_service.refresh_order(db, settings, o_id, gateway)
