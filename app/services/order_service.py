"""Backward-compatible facade re-exporting the CQRS ``app.services.orders`` package."""

from __future__ import annotations

from app.services.orders import (
    MAX_OVERDUE_LIMIT,
    MAX_PAGE_SIZE,
    OrderCommandService,
    OrderQueryService,
    OrderService,
    build_order_summary,
    parse_labels,
    parse_order_items,
    upsert_raw_order,
)

__all__ = [
    "MAX_OVERDUE_LIMIT",
    "MAX_PAGE_SIZE",
    "OrderCommandService",
    "OrderQueryService",
    "OrderService",
    "build_order_summary",
    "parse_labels",
    "parse_order_items",
    "upsert_raw_order",
]
