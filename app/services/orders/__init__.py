"""CQRS order service package splitting read queries and audited write commands."""

from __future__ import annotations

from app.jushuitan.parsers import parse_labels, parse_order_items, upsert_raw_order
from app.services.audit_service import AuditService
from app.services.orders.commands import OrderCommandService
from app.services.orders.query import (
    MAX_OVERDUE_LIMIT,
    MAX_PAGE_SIZE,
    OrderQueryService,
    build_order_summary,
)
from app.services.settings_service import SettingsService


class OrderService(OrderQueryService, OrderCommandService):
    """Combined CQRS facade exposing both read queries and audited write commands."""

    def __init__(
        self,
        settings_service: SettingsService | None = None,
        audit_service: AuditService | None = None,
    ) -> None:
        OrderCommandService.__init__(
            self,
            query_service=self,
            settings_service=settings_service,
            audit_service=audit_service,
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
