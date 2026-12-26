"""Read-side CQRS order query service, supply line-item tagging, and cache refresh."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, String, cast, func, or_, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import OrderCache, utc_now
from app.errors import BadRequestError, JstApiError, NotFoundError
from app.jushuitan.parsers import (
    parse_labels,
    parse_order_items,
    parse_strict_int,
    upsert_raw_order,
)
from app.schemas.common import PaginatedResponse, ensure_tz
from app.schemas.order import OrderDetail, OrderItemWithSupply, OrderSummary
from app.services.settings_service import RuntimeSettings, SettingsService
from app.services.supply_service import SupplyEvaluation, evaluate_inventory_map

logger = logging.getLogger(__name__)

MAX_PAGE_SIZE = 200
MAX_OVERDUE_LIMIT = 100


def _normalize_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _extract_sku_ids_from_items(raw_items: Sequence[Mapping[str, Any]]) -> list[str]:
    sku_ids: list[str] = []
    for item in raw_items:
        raw_sku = item.get("sku_id")
        if raw_sku is None:
            continue
        sku_id = str(raw_sku).strip()
        if sku_id:
            sku_ids.append(sku_id)
    return sku_ids


def _collect_sku_ids(orders: Sequence[OrderCache]) -> list[str]:
    sku_ids: list[str] = []
    for order in orders:
        sku_ids.extend(_extract_sku_ids_from_items(parse_order_items(order.items_json)))
    return sku_ids


def _extract_order_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if not isinstance(payload, dict):
        return []
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    rows = data.get("orders") or data.get("datas") or []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _parse_order_id(raw: Any) -> int | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        return parse_strict_int(raw, field_name="o_id", required=True)
    except ValueError as exc:
        logger.error("Invalid integer field o_id in Jushuitan order payload: %r", raw)
        raise JstApiError("聚水潭订单字段 o_id 数值解析失败") from exc


def _matches_keyword(
    order: OrderCache,
    parsed_items: Sequence[Mapping[str, Any]],
    keyword_lower: str,
) -> bool:
    if order.so_id and keyword_lower in order.so_id.lower():
        return True
    if keyword_lower in str(order.o_id):
        return True
    return any(keyword_lower in str(item.get("sku_id") or "").lower() for item in parsed_items)


def _matches_exact_sku(parsed_items: Sequence[Mapping[str, Any]], target_sku_id: str) -> bool:
    return any(str(item.get("sku_id") or "").strip() == target_sku_id for item in parsed_items)


def _build_order_item(
    raw_item: Mapping[str, Any],
    inv_map: Mapping[str, tuple[SupplyEvaluation, datetime]],
    o_id: int,
) -> OrderItemWithSupply:
    sku_id = str(raw_item.get("sku_id") or "").strip()
    name = str(raw_item.get("name") or "")
    raw_props = raw_item.get("properties_value")
    properties_value = str(raw_props) if raw_props is not None else None
    raw_qty = raw_item.get("qty", 0)
    try:
        qty = int(raw_qty) if raw_qty is not None else 0
    except (TypeError, ValueError):
        logger.warning("Invalid qty %r on order o_id=%s sku_id=%s", raw_qty, o_id, sku_id)
        qty = 0

    inv_entry = inv_map.get(sku_id)
    evaluation = inv_entry[0] if inv_entry is not None else None
    return OrderItemWithSupply(
        sku_id=sku_id,
        name=name,
        properties_value=properties_value,
        qty=qty,
        inventory_qty=evaluation.qty if evaluation is not None else None,
        inventory_order_lock=evaluation.order_lock if evaluation is not None else None,
        available=evaluation.available if evaluation is not None else None,
        in_stock=evaluation.in_stock if evaluation is not None else None,
        low_stock=evaluation.low_stock if evaluation is not None else None,
    )


def build_order_summary(
    order: OrderCache,
    inv_map: dict[str, tuple[SupplyEvaluation, datetime]],
    runtime: RuntimeSettings,
    *,
    now: datetime | None = None,
    overdue_hours_override: int | None = None,
) -> OrderDetail:
    """Assemble ``OrderDetail`` (subclass of ``OrderSummary``) with supply tags and overdue flags.

    All supply evaluation fields come strictly from ``inv_map`` produced by
    ``supply_service.evaluate_inventory_map``. SKUs missing from ``inv_map`` keep
    ``None`` inventory fields (never fabricated as zero).
    """
    current_now = _normalize_utc(now) if now is not None else utc_now()
    raw_items = parse_order_items(order.items_json)
    labels = parse_labels(order.labels_json)
    items = [_build_order_item(raw_item, inv_map, order.o_id) for raw_item in raw_items]

    # Strictly reflect PRD §3.1: in_stock is False means available <= 0;
    # missing inventory (in_stock is None) is not conflated with confirmed shortage.
    has_out_of_stock = any(item.in_stock is False for item in items)
    is_released = runtime.release_label in labels

    waiting_hours: float | None = None
    if order.pay_date is not None:
        elapsed_seconds = (current_now - _normalize_utc(order.pay_date)).total_seconds()
        waiting_hours = round(max(0.0, elapsed_seconds / 3600.0), 1)

    effective_overdue_hours = (
        overdue_hours_override
        if overdue_hours_override is not None
        else runtime.supplier_overdue_hours
    )
    is_overdue = (order.status == "WaitOuterSent") and (
        waiting_hours is not None and waiting_hours > effective_overdue_hours
    )

    return OrderDetail(
        o_id=order.o_id,
        so_id=order.so_id or "",
        shop_id=order.shop_id,
        shop_name=order.shop_name,
        order_type=order.order_type,
        order_from=order.order_from,
        status=order.status or "",
        pay_date=ensure_tz(order.pay_date),
        waiting_hours=waiting_hours,
        is_overdue=is_overdue,
        labels=labels,
        is_released=is_released,
        has_out_of_stock=has_out_of_stock,
        buyer_message=order.buyer_message,
        remark=order.remark,
        wms_co_id=order.wms_co_id,
        lc_id=order.lc_id,
        logistics_company=order.logistics_company,
        l_id=order.l_id,
        items=items,
        synced_at=ensure_tz(order.synced_at),
    )


class OrderQueryService:
    """Read-side service for order queries, supply tagging, overdue tracking, and cache refresh."""

    @staticmethod
    def list_orders(
        db: Session,
        app_settings: Settings,
        *,
        status: str | None = None,
        keyword: str | None = None,
        sku_id: str | None = None,
        hours: int | None = None,
        only_overdue: bool = False,
        only_shortage: bool = False,
        page: int = 1,
        page_size: int = 20,
        now: datetime | None = None,
    ) -> PaginatedResponse[OrderSummary]:
        """Paginate cached orders with supply line-item tagging and optional filters."""
        if isinstance(page, bool) or page < 1:
            raise BadRequestError("page 必须大于或等于 1")
        if isinstance(page_size, bool) or page_size < 1 or page_size > MAX_PAGE_SIZE:
            raise BadRequestError(f"page_size 必须在 1 到 {MAX_PAGE_SIZE} 之间")
        if hours is not None and (isinstance(hours, bool) or hours < 1):
            raise BadRequestError("hours 必须大于或等于 1")

        normalized_status = status.strip() if status and status.strip() else None
        normalized_keyword = keyword.strip() if keyword and keyword.strip() else None
        normalized_sku_id = sku_id.strip() if sku_id and sku_id.strip() else None
        current_now = _normalize_utc(now) if now is not None else utc_now()
        runtime = SettingsService.get_runtime_settings(db, app_settings)

        filters: list[ColumnElement[bool]] = []
        if normalized_status is not None:
            filters.append(OrderCache.status == normalized_status)
        if only_overdue:
            filters.append(OrderCache.status == "WaitOuterSent")
            filters.append(OrderCache.pay_date.is_not(None))
        if hours is not None:
            cutoff = current_now - timedelta(hours=hours)
            filters.append(or_(OrderCache.pay_date >= cutoff, OrderCache.jst_modified >= cutoff))
        if normalized_keyword is not None:
            pattern = f"%{_escape_like(normalized_keyword)}%"
            filters.append(
                or_(
                    OrderCache.so_id.ilike(pattern, escape="\\"),
                    cast(OrderCache.o_id, String).ilike(pattern, escape="\\"),
                    OrderCache.items_json.ilike(pattern, escape="\\"),
                )
            )
        if normalized_sku_id is not None:
            filters.append(OrderCache.items_json.contains(normalized_sku_id))

        order_by = (OrderCache.pay_date.desc().nullslast(), OrderCache.o_id.desc())
        needs_post_filter = bool(
            only_overdue or only_shortage or normalized_keyword or normalized_sku_id
        )

        if not needs_post_filter:
            total = int(
                db.scalar(
                    select(func.count(OrderCache.o_id)).select_from(OrderCache).where(*filters)
                )
                or 0
            )
            page_orders = db.scalars(
                select(OrderCache)
                .where(*filters)
                .order_by(*order_by)
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).all()
            inv_map = evaluate_inventory_map(
                db, _collect_sku_ids(page_orders), runtime.low_stock_threshold
            )
            items: list[OrderSummary] = [
                build_order_summary(order, inv_map, runtime, now=current_now)
                for order in page_orders
            ]
            return PaginatedResponse[OrderSummary](
                items=items,
                page=page,
                page_size=page_size,
                total=total,
                has_more=(page * page_size) < total,
            )

        candidates = db.scalars(select(OrderCache).where(*filters).order_by(*order_by)).all()
        keyword_lower = normalized_keyword.lower() if normalized_keyword is not None else None

        matched_orders: list[OrderCache] = []
        candidate_sku_ids: list[str] = []
        for order in candidates:
            parsed_items = parse_order_items(order.items_json)
            if keyword_lower is not None and not _matches_keyword(
                order, parsed_items, keyword_lower
            ):
                continue
            if normalized_sku_id is not None and not _matches_exact_sku(
                parsed_items, normalized_sku_id
            ):
                continue
            matched_orders.append(order)
            candidate_sku_ids.extend(_extract_sku_ids_from_items(parsed_items))

        inv_map = evaluate_inventory_map(db, candidate_sku_ids, runtime.low_stock_threshold)
        filtered_summaries: list[OrderSummary] = []
        for order in matched_orders:
            summary = build_order_summary(order, inv_map, runtime, now=current_now)
            if only_overdue and not summary.is_overdue:
                continue
            if only_shortage and not summary.has_out_of_stock:
                continue
            filtered_summaries.append(summary)

        total = len(filtered_summaries)
        start = (page - 1) * page_size
        end = start + page_size
        return PaginatedResponse[OrderSummary](
            items=filtered_summaries[start:end],
            page=page,
            page_size=page_size,
            total=total,
            has_more=end < total,
        )

    @staticmethod
    def get_order_detail(
        db: Session,
        app_settings: Settings,
        *,
        o_id: int | None = None,
        so_id: str | None = None,
        now: datetime | None = None,
    ) -> OrderDetail:
        """Return full order details with supply tagging by ``o_id`` or ``so_id``."""
        normalized_so_id = so_id.strip() if so_id and so_id.strip() else None
        if o_id is None and normalized_so_id is None:
            raise BadRequestError("o_id 与 so_id 不能同时为空")

        if o_id is not None:
            order = db.get(OrderCache, o_id)
            if (
                order is not None
                and normalized_so_id is not None
                and order.so_id != normalized_so_id
            ):
                order = None
        else:
            order = db.scalar(
                select(OrderCache)
                .where(OrderCache.so_id == normalized_so_id)
                .order_by(OrderCache.pay_date.desc().nullslast(), OrderCache.o_id.desc())
                .limit(1)
            )

        if order is None:
            identifier = f"o_id={o_id}" if o_id is not None else f"so_id={normalized_so_id}"
            raise NotFoundError(f"订单不存在（{identifier}）")

        runtime = SettingsService.get_runtime_settings(db, app_settings)
        sku_ids = _extract_sku_ids_from_items(parse_order_items(order.items_json))
        inv_map = evaluate_inventory_map(db, sku_ids, runtime.low_stock_threshold)
        return build_order_summary(order, inv_map, runtime, now=now)

    @staticmethod
    def list_overdue_supplier_orders(
        db: Session,
        app_settings: Settings,
        *,
        overdue_hours: int | None = None,
        limit: int = 50,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """List ``WaitOuterSent`` orders exceeding ``overdue_hours``, longest waiting first."""
        if isinstance(limit, bool) or limit < 1 or limit > MAX_OVERDUE_LIMIT:
            raise BadRequestError(f"limit 必须在 1 到 {MAX_OVERDUE_LIMIT} 之间")
        if overdue_hours is not None and (isinstance(overdue_hours, bool) or overdue_hours < 1):
            raise BadRequestError("overdue_hours 必须大于或等于 1")

        runtime = SettingsService.get_runtime_settings(db, app_settings)
        effective_overdue_hours = (
            overdue_hours if overdue_hours is not None else runtime.supplier_overdue_hours
        )
        current_now = _normalize_utc(now) if now is not None else utc_now()

        candidates = db.scalars(
            select(OrderCache).where(
                OrderCache.status == "WaitOuterSent",
                OrderCache.pay_date.is_not(None),
            )
        ).all()
        inv_map = evaluate_inventory_map(
            db, _collect_sku_ids(candidates), runtime.low_stock_threshold
        )

        overdue_pairs: list[tuple[float, float, int, OrderSummary]] = []
        for order in candidates:
            summary = build_order_summary(
                order,
                inv_map,
                runtime,
                now=current_now,
                overdue_hours_override=effective_overdue_hours,
            )
            if not summary.is_overdue:
                continue
            raw_elapsed = (
                (current_now - _normalize_utc(order.pay_date)).total_seconds()
                if order.pay_date is not None
                else 0.0
            )
            overdue_pairs.append((summary.waiting_hours or 0.0, raw_elapsed, order.o_id, summary))

        overdue_pairs.sort(key=lambda entry: (entry[0], entry[1], entry[2]), reverse=True)
        items = [entry[3] for entry in overdue_pairs]
        return {
            "overdue_hours": effective_overdue_hours,
            "total": len(items),
            "items": items[:limit],
        }

    @staticmethod
    async def refresh_order(
        db: Session,
        app_settings: Settings,
        o_id: int,
        gateway: Any,
        *,
        now: datetime | None = None,
    ) -> OrderDetail:
        """Fetch live order state from Jushuitan, upsert ``order_cache``, and return detail."""
        if gateway is None:
            raise BadRequestError("刷新订单需要聚水潭网关客户端")

        payload = await gateway.query_orders(o_ids=[o_id])
        rows = _extract_order_rows(payload)
        matched_row = next(
            (row for row in rows if _parse_order_id(row.get("o_id")) == o_id),
            None,
        )
        if matched_row is None:
            raise NotFoundError(f"订单 {o_id} 不存在")

        upsert_raw_order(db, matched_row, synced_at=now)
        db.commit()
        return OrderQueryService.get_order_detail(db, app_settings, o_id=o_id, now=now)
