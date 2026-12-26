"""Dashboard aggregation service combining order todos, shortages, sync status, and token info."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import InventoryCache, JstTokenState, OrderCache, utc_now
from app.schemas.common import ensure_tz
from app.schemas.dashboard import DashboardResponse
from app.services.order_service import OrderService
from app.services.settings_service import SettingsService
from app.services.supply_service import SupplyService


def _normalize_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _resolve_jst_token_status(
    db: Session,
    now: datetime,
) -> tuple[datetime | None, int | None]:
    token_row = db.get(JstTokenState, 1)
    if token_row is None:
        return None, None

    expires_at = _normalize_utc(token_row.expires_at)
    remaining_days = max(0, int((expires_at - now).total_seconds() // 86400))
    return ensure_tz(expires_at), remaining_days


class DashboardService:
    """Domain service assembling operational dashboard overview metrics."""

    @staticmethod
    def get_overview(
        db: Session,
        settings: Settings,
        *,
        now: datetime | None = None,
    ) -> DashboardResponse:
        """Return dashboard todo counts, latest sync timestamps, and Jushuitan token status."""
        current_now = _normalize_utc(now) if now is not None else utc_now()
        runtime = SettingsService.get_runtime_settings(db, settings)

        wait_confirm_count = OrderService.list_orders(
            db,
            settings,
            status="WaitConfirm",
            page=1,
            page_size=1,
            now=current_now,
        ).total
        question_count = OrderService.list_orders(
            db,
            settings,
            status="Question",
            page=1,
            page_size=1,
            now=current_now,
        ).total
        wait_confirm_with_shortage_count = OrderService.list_orders(
            db,
            settings,
            status="WaitConfirm",
            only_shortage=True,
            page=1,
            page_size=1,
            now=current_now,
        ).total
        overdue_supplier_count = int(
            OrderService.list_overdue_supplier_orders(
                db,
                settings,
                overdue_hours=runtime.supplier_overdue_hours,
                limit=1,
                now=current_now,
            )["total"]
        )
        out_of_stock_sku_count = SupplyService.list_out_of_stock(
            db,
            settings,
            mode="out_of_stock",
            limit=1,
        ).total

        inventory_synced_at = ensure_tz(db.scalar(select(func.max(InventoryCache.synced_at))))
        order_synced_at = ensure_tz(db.scalar(select(func.max(OrderCache.synced_at))))
        jst_token_expires_at, jst_token_remaining_days = _resolve_jst_token_status(db, current_now)

        return DashboardResponse(
            wait_confirm_count=wait_confirm_count,
            question_count=question_count,
            overdue_supplier_count=overdue_supplier_count,
            out_of_stock_sku_count=out_of_stock_sku_count,
            wait_confirm_with_shortage_count=wait_confirm_with_shortage_count,
            inventory_synced_at=inventory_synced_at,
            order_synced_at=order_synced_at,
            jst_token_expires_at=jst_token_expires_at,
            jst_token_remaining_days=jst_token_remaining_days,
            release_label=runtime.release_label,
            supplier_overdue_hours=runtime.supplier_overdue_hours,
        )
