"""Order read, refresh, and audited write REST endpoints (/api/v1/orders/*)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import (
    OPERATOR_PLUS,
    VIEWER_PLUS,
    get_app_settings,
    get_jst_gateway,
    require_roles,
)
from app.config import Settings
from app.db.models import User
from app.db.session import get_db
from app.jushuitan.gateway import JushuitanGateway
from app.schemas.common import PaginatedResponse
from app.schemas.order import (
    CancelOrderRequest,
    ExceptionOrderRequest,
    LogisticsOrderRequest,
    OrderDetail,
    OrderStatusLiteral,
    OrderSummary,
    ReleaseOrderRequest,
    RemarkOrderRequest,
    WarehouseOrderRequest,
)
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


@router.post("/{o_id}/release", response_model=OrderDetail)
async def release_order(
    o_id: int,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    gateway: Annotated[JushuitanGateway, Depends(get_jst_gateway)],
    user: Annotated[User, Depends(require_roles(*OPERATOR_PLUS))],
    payload: ReleaseOrderRequest | None = None,
) -> OrderDetail:
    """Release a WaitConfirm order to upstream supplier by uploading release label."""
    req = payload or ReleaseOrderRequest()
    return await order_service.release_order(
        db,
        settings,
        o_id=o_id,
        user=user,
        gateway=gateway,
        remark=req.remark,
        confirm_shortage=req.confirm_shortage,
    )


@router.post("/{o_id}/exception", response_model=OrderDetail)
async def mark_order_exception(
    o_id: int,
    payload: ExceptionOrderRequest,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    gateway: Annotated[JushuitanGateway, Depends(get_jst_gateway)],
    user: Annotated[User, Depends(require_roles(*OPERATOR_PLUS))],
) -> OrderDetail:
    """Mark an order as exception and stop downstream fulfillment."""
    return await order_service.mark_exception(
        db,
        settings,
        o_id=o_id,
        user=user,
        gateway=gateway,
        reason=payload.reason,
    )


@router.post("/{o_id}/remark", response_model=OrderDetail)
async def update_order_remark(
    o_id: int,
    payload: RemarkOrderRequest,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    gateway: Annotated[JushuitanGateway, Depends(get_jst_gateway)],
    user: Annotated[User, Depends(require_roles(*OPERATOR_PLUS))],
) -> OrderDetail:
    """Update seller remark on an order."""
    return await order_service.update_remark(
        db,
        settings,
        o_id=o_id,
        user=user,
        gateway=gateway,
        remark=payload.remark,
    )


@router.post("/{o_id}/warehouse", response_model=OrderDetail)
async def modify_order_warehouse(
    o_id: int,
    payload: WarehouseOrderRequest,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    gateway: Annotated[JushuitanGateway, Depends(get_jst_gateway)],
    user: Annotated[User, Depends(require_roles(*OPERATOR_PLUS))],
) -> OrderDetail:
    """Switch the shipping/distribution warehouse on an order."""
    return await order_service.modify_warehouse(
        db,
        settings,
        o_id=o_id,
        user=user,
        gateway=gateway,
        wms_co_id=payload.wms_co_id,
    )


@router.post("/{o_id}/logistics", response_model=OrderDetail)
async def modify_order_logistics(
    o_id: int,
    payload: LogisticsOrderRequest,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    gateway: Annotated[JushuitanGateway, Depends(get_jst_gateway)],
    user: Annotated[User, Depends(require_roles(*OPERATOR_PLUS))],
) -> OrderDetail:
    """Change the logistics company on an order."""
    return await order_service.modify_logistics(
        db,
        settings,
        o_id=o_id,
        user=user,
        gateway=gateway,
        lc_id=payload.lc_id,
    )


@router.post("/{o_id}/cancel", response_model=OrderDetail)
async def cancel_order(
    o_id: int,
    payload: CancelOrderRequest,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    gateway: Annotated[JushuitanGateway, Depends(get_jst_gateway)],
    user: Annotated[User, Depends(require_roles(*OPERATOR_PLUS))],
) -> OrderDetail:
    """Cancel an eligible unshipped order by internal o_id."""
    return await order_service.cancel_order(
        db,
        settings,
        o_id=o_id,
        user=user,
        gateway=gateway,
        reason=payload.reason,
    )
