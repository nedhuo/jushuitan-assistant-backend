"""Pydantic schema for the dashboard overview endpoint (API_CONTRACT.md §二.2)."""

from pydantic import BaseModel

from app.schemas.common import OptionalAwareDatetime


class DashboardResponse(BaseModel):
    """Aggregated operational counts, sync timestamps, and Jushuitan token status."""

    wait_confirm_count: int
    question_count: int
    overdue_supplier_count: int
    out_of_stock_sku_count: int
    wait_confirm_with_shortage_count: int
    inventory_synced_at: OptionalAwareDatetime = None
    order_synced_at: OptionalAwareDatetime = None
    jst_token_expires_at: OptionalAwareDatetime = None
    jst_token_remaining_days: int | None = None
    release_label: str
    supplier_overdue_hours: int
