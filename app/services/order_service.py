"""Order read/write business logic, supply tagging, overdue tracking, and audit logging."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, String, cast, func, or_, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import OrderCache, User, utc_now
from app.errors import (
    BadRequestError,
    InvalidStateError,
    JstApiError,
    NotFoundError,
    OrderAlreadyReleasedError,
    ShortageConfirmRequiredError,
)
from app.schemas.common import SHANGHAI_TZ, PaginatedResponse, ensure_tz
from app.schemas.order import OrderDetail, OrderItemWithSupply, OrderSummary
from app.services.audit_service import AuditResultStatus, AuditService
from app.services.settings_service import RuntimeSettings, SettingsService
from app.services.supply_service import SupplyEvaluation, evaluate_inventory_map

logger = logging.getLogger(__name__)

MAX_PAGE_SIZE = 200
MAX_OVERDUE_LIMIT = 100

_EXCEPTION_ALLOWED_STATUSES: frozenset[str] = frozenset(
    {"WaitConfirm", "WaitOuterSent", "Delivering"}
)
_WAREHOUSE_ALLOWED_STATUSES: frozenset[str] = frozenset({"WaitConfirm", "Question"})
_LOGISTICS_ALLOWED_STATUSES: frozenset[str] = frozenset({"WaitConfirm", "Question"})
_CANCEL_ALLOWED_STATUSES: frozenset[str] = frozenset({"WaitPay", "WaitConfirm", "Question"})


def _normalize_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_jst_datetime(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo is not None else raw.replace(tzinfo=SHANGHAI_TZ)
        return dt.astimezone(UTC)
    if not isinstance(raw, str):
        logger.warning("Ignoring non-string Jushuitan timestamp: %r", raw)
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        logger.warning("Ignoring unparseable Jushuitan timestamp: %r", text)
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI_TZ)
    return dt.astimezone(UTC)


def _parse_optional_int(raw: Any, *, field_name: str) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise JstApiError(f"聚水潭订单字段 {field_name} 类型非法")
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        logger.error("Invalid integer field %s in Jushuitan order payload: %r", field_name, raw)
        raise JstApiError(f"聚水潭订单字段 {field_name} 数值解析失败") from exc


def _parse_optional_str(raw: Any) -> str | None:
    if raw is None:
        return None
    return str(raw)


def parse_order_items(items_json: str) -> list[dict[str, Any]]:
    """Safely parse ``OrderCache.items_json`` into a list of line-item dicts."""
    if not items_json or not isinstance(items_json, str):
        return []
    try:
        parsed = json.loads(items_json)
    except json.JSONDecodeError:
        logger.warning("Failed to parse order items_json: %r", items_json[:200])
        return []
    if not isinstance(parsed, list):
        logger.warning("Expected JSON list for order items_json, got %s", type(parsed).__name__)
        return []
    return [item for item in parsed if isinstance(item, dict)]


def parse_labels(labels_json: str) -> list[str]:
    """Safely parse ``OrderCache.labels_json`` into a list of non-empty label strings."""
    if not labels_json or not isinstance(labels_json, str):
        return []
    try:
        parsed = json.loads(labels_json)
    except json.JSONDecodeError:
        logger.warning("Failed to parse order labels_json: %r", labels_json[:200])
        return []
    if not isinstance(parsed, list):
        logger.warning("Expected JSON list for order labels_json, got %s", type(parsed).__name__)
        return []
    return [str(label).strip() for label in parsed if label is not None and str(label).strip()]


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


def _normalize_raw_labels(raw: Mapping[str, Any]) -> list[str]:
    if "labels" in raw:
        val = raw.get("labels")
        if val is None:
            return []
        if isinstance(val, list):
            return [str(item).strip() for item in val if item is not None and str(item).strip()]
        if isinstance(val, str):
            text = val.strip()
            if not text:
                return []
            if text.startswith("["):
                return parse_labels(text)
            return [part.strip() for part in text.split(",") if part.strip()]
        logger.warning("Ignoring unsupported Jushuitan labels value: %r", val)
        return []

    raw_labels_json = raw.get("labels_json")
    if isinstance(raw_labels_json, str):
        return parse_labels(raw_labels_json)
    return []


def _normalize_raw_items(raw: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_items: list[Any]
    if "items" in raw:
        val = raw.get("items")
        raw_items = val if isinstance(val, list) else []
    elif isinstance(raw.get("items_json"), str):
        raw_items = parse_order_items(raw["items_json"])
    else:
        raw_items = []

    normalized: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            logger.warning("Skipping non-mapping order line item: %r", item)
            continue
        sku_id = str(item.get("sku_id") or "").strip()
        name = str(item.get("name") or "")
        raw_props = item.get("properties_value")
        properties_value = str(raw_props) if raw_props is not None else None
        raw_qty = item.get("qty", 0)
        qty = _parse_optional_int(raw_qty, field_name="items.qty") if raw_qty is not None else 0
        normalized.append(
            {
                "sku_id": sku_id,
                "name": name,
                "properties_value": properties_value,
                "qty": qty if qty is not None else 0,
            }
        )
    return normalized


def _extract_order_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if not isinstance(payload, dict):
        return []
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    rows = data.get("orders") or data.get("datas") or []
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def upsert_raw_order(
    db: Session,
    raw: Mapping[str, Any],
    *,
    synced_at: datetime | None = None,
) -> OrderCache:
    """Parse a raw Jushuitan order dict and upsert it into ``order_cache``.

    Flushes the session so subsequent queries in the same transaction observe the row;
    callers control transaction commit boundaries.
    """
    o_id = _parse_optional_int(raw.get("o_id"), field_name="o_id")
    if o_id is None:
        logger.error("Jushuitan order payload missing o_id: %r", raw)
        raise JstApiError("聚水潭订单返回缺少 o_id 字段")

    so_id = _parse_optional_str(raw.get("so_id"))
    shop_id = _parse_optional_int(raw.get("shop_id"), field_name="shop_id")
    shop_name = _parse_optional_str(raw.get("shop_name"))
    raw_order_type = raw.get("order_type") if raw.get("order_type") is not None else raw.get("type")
    order_type = _parse_optional_str(raw_order_type)
    order_from = _parse_optional_str(raw.get("order_from"))
    status = _parse_optional_str(raw.get("status"))
    pay_date = _parse_jst_datetime(raw.get("pay_date"))
    labels_json = json.dumps(
        _normalize_raw_labels(raw),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    buyer_message = _parse_optional_str(raw.get("buyer_message"))
    remark = _parse_optional_str(raw.get("remark"))
    wms_co_id = _parse_optional_int(raw.get("wms_co_id"), field_name="wms_co_id")
    lc_id = _parse_optional_str(raw.get("lc_id"))
    logistics_company = _parse_optional_str(raw.get("logistics_company"))
    l_id = _parse_optional_str(raw.get("l_id"))
    items_json = json.dumps(
        _normalize_raw_items(raw),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    raw_modified = (
        raw.get("modified") if raw.get("modified") is not None else raw.get("jst_modified")
    )
    jst_modified = _parse_jst_datetime(raw_modified)
    effective_synced_at = _normalize_utc(synced_at) if synced_at is not None else utc_now()

    existing = db.get(OrderCache, o_id)
    if existing is None:
        existing = OrderCache(
            o_id=o_id,
            so_id=so_id,
            shop_id=shop_id,
            shop_name=shop_name,
            order_type=order_type,
            order_from=order_from,
            status=status,
            pay_date=pay_date,
            labels_json=labels_json,
            buyer_message=buyer_message,
            remark=remark,
            wms_co_id=wms_co_id,
            lc_id=lc_id,
            logistics_company=logistics_company,
            l_id=l_id,
            items_json=items_json,
            jst_modified=jst_modified,
            synced_at=effective_synced_at,
        )
        db.add(existing)
    else:
        existing.so_id = so_id
        existing.shop_id = shop_id
        existing.shop_name = shop_name
        existing.order_type = order_type
        existing.order_from = order_from
        existing.status = status
        existing.pay_date = pay_date
        existing.labels_json = labels_json
        existing.buyer_message = buyer_message
        existing.remark = remark
        existing.wms_co_id = wms_co_id
        existing.lc_id = lc_id
        existing.logistics_company = logistics_company
        existing.l_id = l_id
        existing.items_json = items_json
        if jst_modified is not None:
            existing.jst_modified = jst_modified
        existing.synced_at = effective_synced_at

    db.flush()
    return existing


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

    items: list[OrderItemWithSupply] = []
    for raw_item in raw_items:
        sku_id = str(raw_item.get("sku_id") or "").strip()
        name = str(raw_item.get("name") or "")
        raw_props = raw_item.get("properties_value")
        properties_value = str(raw_props) if raw_props is not None else None
        raw_qty = raw_item.get("qty", 0)
        try:
            qty = int(raw_qty) if raw_qty is not None else 0
        except (TypeError, ValueError):
            logger.warning("Invalid qty %r on order o_id=%s sku_id=%s", raw_qty, order.o_id, sku_id)
            qty = 0

        inv_entry = inv_map.get(sku_id)
        if inv_entry is not None:
            evaluation, _inv_synced_at = inv_entry
            items.append(
                OrderItemWithSupply(
                    sku_id=sku_id,
                    name=name,
                    properties_value=properties_value,
                    qty=qty,
                    inventory_qty=evaluation.qty,
                    inventory_order_lock=evaluation.order_lock,
                    available=evaluation.available,
                    in_stock=evaluation.in_stock,
                    low_stock=evaluation.low_stock,
                )
            )
        else:
            items.append(
                OrderItemWithSupply(
                    sku_id=sku_id,
                    name=name,
                    properties_value=properties_value,
                    qty=qty,
                    inventory_qty=None,
                    inventory_order_lock=None,
                    available=None,
                    in_stock=None,
                    low_stock=None,
                )
            )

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


class OrderService:
    """Business service for order queries, supply tagging, overdue tracking, and audited writes."""

    def __init__(self, audit_service: AuditService | None = None) -> None:
        self._audit = audit_service or AuditService()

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
            all_sku_ids: list[str] = []
            for order in page_orders:
                all_sku_ids.extend(_extract_sku_ids_from_items(parse_order_items(order.items_json)))
            inv_map = evaluate_inventory_map(db, all_sku_ids, runtime.low_stock_threshold)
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

        order: OrderCache | None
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

        all_sku_ids: list[str] = []
        for order in candidates:
            all_sku_ids.extend(_extract_sku_ids_from_items(parse_order_items(order.items_json)))
        inv_map = evaluate_inventory_map(db, all_sku_ids, runtime.low_stock_threshold)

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
        if not rows:
            raise NotFoundError(f"订单 {o_id} 不存在")

        matched_row: dict[str, Any] | None = None
        for row in rows:
            row_o_id = _parse_optional_int(row.get("o_id"), field_name="o_id")
            if row_o_id == o_id:
                matched_row = row
                break
        if matched_row is None:
            raise NotFoundError(f"订单 {o_id} 不存在")

        upsert_raw_order(db, matched_row, synced_at=now)
        db.commit()
        return OrderService.get_order_detail(db, app_settings, o_id=o_id, now=now)

    def _record_audit(
        self,
        db: Session,
        *,
        user: User,
        action: str,
        o_id: int,
        request_payload: Mapping[str, Any],
        result_status: AuditResultStatus,
        error_message: str | None = None,
    ) -> None:
        self._audit.record(
            db,
            user=user,
            action=action,
            target_id=str(o_id),
            request_payload=request_payload,
            result_status=result_status,
            error_message=error_message,
        )

    def _load_order_for_write(
        self,
        db: Session,
        app_settings: Settings,
        *,
        o_id: int,
        user: User,
        action: str,
        request_payload: Mapping[str, Any],
    ) -> OrderDetail:
        try:
            return self.get_order_detail(db, app_settings, o_id=o_id)
        except Exception as exc:
            self._record_audit(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                result_status="failed",
                error_message=str(exc),
            )
            raise

    async def _call_gateway_audited(
        self,
        db: Session,
        *,
        user: User,
        action: str,
        o_id: int,
        request_payload: Mapping[str, Any],
        gateway: Any,
        operation: Callable[[], Awaitable[Any]],
    ) -> None:
        if gateway is None:
            msg = "订单写操作需要聚水潭网关客户端"
            self._record_audit(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                result_status="failed",
                error_message=msg,
            )
            raise BadRequestError(msg)
        try:
            await operation()
        except Exception as exc:
            self._record_audit(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                result_status="failed",
                error_message=str(exc),
            )
            raise

    async def _refresh_after_write(
        self,
        db: Session,
        app_settings: Settings,
        o_id: int,
        gateway: Any,
    ) -> OrderDetail:
        try:
            return await self.refresh_order(db, app_settings, o_id, gateway)
        except Exception as exc:
            logger.warning(
                "Post-write refresh failed for o_id=%s after upstream write succeeded: %s",
                o_id,
                exc,
            )
            db.rollback()
            return self.get_order_detail(db, app_settings, o_id=o_id)

    async def release_order(
        self,
        db: Session,
        app_settings: Settings,
        *,
        o_id: int,
        user: User,
        gateway: Any,
        remark: str | None = None,
        confirm_shortage: bool = False,
    ) -> OrderDetail:
        """Release a WaitConfirm order by tagging release_label (writing remark first if given)."""
        action = "order.release"
        cleaned_remark = remark.strip() if remark is not None else ""
        request_payload: dict[str, Any] = {
            "remark": cleaned_remark or None,
            "confirm_shortage": confirm_shortage,
        }

        detail = self._load_order_for_write(
            db,
            app_settings,
            o_id=o_id,
            user=user,
            action=action,
            request_payload=request_payload,
        )
        runtime = SettingsService.get_runtime_settings(db, app_settings)
        request_payload["release_label"] = runtime.release_label

        # Guard 1: Idempotency — already tagged orders return 409 noop without calling Jushuitan.
        if detail.is_released:
            msg = "该订单已打上放行标签，无需重复操作"
            self._record_audit(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                result_status="noop",
                error_message=msg,
            )
            raise OrderAlreadyReleasedError(msg)

        # Guard 2: Only WaitConfirm orders may be released.
        if detail.status != "WaitConfirm":
            msg = f"当前订单状态 {detail.status} 不允许放行推单"
            self._record_audit(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                result_status="failed",
                error_message=msg,
            )
            raise InvalidStateError(msg)

        # Guard 3: Hard shortage check based on supply_service single source of truth.
        if detail.has_out_of_stock and not confirm_shortage:
            msg = "订单含缺货 SKU，放行推单需显式传 confirm_shortage=true"
            self._record_audit(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                result_status="failed",
                error_message=msg,
            )
            raise ShortageConfirmRequiredError(msg)

        # Step 1: Write remark FIRST when provided; abort release immediately if remark fails.
        if cleaned_remark:
            await self._call_gateway_audited(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                gateway=gateway,
                operation=lambda: gateway.update_order_remark(o_id=o_id, remark=cleaned_remark),
            )

        # Step 2: Upload release label to trigger ERP auto-approval.
        await self._call_gateway_audited(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            gateway=gateway,
            operation=lambda: gateway.upload_order_label(
                o_id=o_id, labels=[runtime.release_label]
            ),
        )

        # Step 3: Commit success audit BEFORE post-write refresh.
        self._record_audit(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            result_status="success",
        )

        # Step 4: Refresh single order cache and return latest detail.
        return await self._refresh_after_write(db, app_settings, o_id, gateway)

    async def mark_exception(
        self,
        db: Session,
        app_settings: Settings,
        *,
        o_id: int,
        user: User,
        gateway: Any,
        reason: str,
    ) -> OrderDetail:
        """Mark an order as exception in Jushuitan, audit the attempt, and refresh cache."""
        action = "order.exception"
        cleaned_reason = reason.strip()
        request_payload = {"reason": cleaned_reason}

        if not cleaned_reason:
            msg = "转异常原因不能为空"
            self._record_audit(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                result_status="failed",
                error_message=msg,
            )
            raise BadRequestError(msg)

        detail = self._load_order_for_write(
            db,
            app_settings,
            o_id=o_id,
            user=user,
            action=action,
            request_payload=request_payload,
        )
        if detail.status not in _EXCEPTION_ALLOWED_STATUSES:
            msg = f"当前订单状态 {detail.status} 不允许转异常"
            self._record_audit(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                result_status="failed",
                error_message=msg,
            )
            raise InvalidStateError(msg)

        await self._call_gateway_audited(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            gateway=gateway,
            operation=lambda: gateway.mark_order_exception(
                o_id=o_id, question_desc=cleaned_reason
            ),
        )
        self._record_audit(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            result_status="success",
        )
        return await self._refresh_after_write(db, app_settings, o_id, gateway)

    async def update_remark(
        self,
        db: Session,
        app_settings: Settings,
        *,
        o_id: int,
        user: User,
        gateway: Any,
        remark: str,
    ) -> OrderDetail:
        """Update seller remark on an order, audit the attempt, and refresh cache."""
        action = "order.remark"
        request_payload = {"remark": remark}

        detail = self._load_order_for_write(
            db,
            app_settings,
            o_id=o_id,
            user=user,
            action=action,
            request_payload=request_payload,
        )
        if detail.status == "Cancelled":
            msg = f"当前订单状态 {detail.status} 不允许修改备注"
            self._record_audit(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                result_status="failed",
                error_message=msg,
            )
            raise InvalidStateError(msg)

        await self._call_gateway_audited(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            gateway=gateway,
            operation=lambda: gateway.update_order_remark(o_id=o_id, remark=remark),
        )
        self._record_audit(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            result_status="success",
        )
        return await self._refresh_after_write(db, app_settings, o_id, gateway)

    async def modify_warehouse(
        self,
        db: Session,
        app_settings: Settings,
        *,
        o_id: int,
        user: User,
        gateway: Any,
        wms_co_id: int,
    ) -> OrderDetail:
        """Change order shipping warehouse in Jushuitan, audit the attempt, and refresh cache."""
        action = "order.warehouse"
        request_payload = {"wms_co_id": wms_co_id}

        detail = self._load_order_for_write(
            db,
            app_settings,
            o_id=o_id,
            user=user,
            action=action,
            request_payload=request_payload,
        )
        if detail.status not in _WAREHOUSE_ALLOWED_STATUSES:
            msg = f"当前订单状态 {detail.status} 不允许切换发货仓"
            self._record_audit(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                result_status="failed",
                error_message=msg,
            )
            raise InvalidStateError(msg)

        await self._call_gateway_audited(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            gateway=gateway,
            operation=lambda: gateway.modify_order_warehouse(o_id=o_id, wms_co_id=wms_co_id),
        )
        self._record_audit(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            result_status="success",
        )
        return await self._refresh_after_write(db, app_settings, o_id, gateway)

    async def modify_logistics(
        self,
        db: Session,
        app_settings: Settings,
        *,
        o_id: int,
        user: User,
        gateway: Any,
        lc_id: str,
    ) -> OrderDetail:
        """Change order logistics company in Jushuitan, audit the attempt, and refresh cache."""
        action = "order.logistics"
        cleaned_lc_id = lc_id.strip()
        request_payload = {"lc_id": cleaned_lc_id}

        if not cleaned_lc_id:
            msg = "物流公司编码 lc_id 不能为空"
            self._record_audit(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                result_status="failed",
                error_message=msg,
            )
            raise BadRequestError(msg)

        detail = self._load_order_for_write(
            db,
            app_settings,
            o_id=o_id,
            user=user,
            action=action,
            request_payload=request_payload,
        )
        if detail.status not in _LOGISTICS_ALLOWED_STATUSES:
            msg = f"当前订单状态 {detail.status} 不允许修改快递公司"
            self._record_audit(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                result_status="failed",
                error_message=msg,
            )
            raise InvalidStateError(msg)

        await self._call_gateway_audited(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            gateway=gateway,
            operation=lambda: gateway.modify_order_logistics(o_id=o_id, lc_id=cleaned_lc_id),
        )
        self._record_audit(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            result_status="success",
        )
        return await self._refresh_after_write(db, app_settings, o_id, gateway)

    async def cancel_order(
        self,
        db: Session,
        app_settings: Settings,
        *,
        o_id: int,
        user: User,
        gateway: Any,
        reason: str,
    ) -> OrderDetail:
        """Cancel an eligible unshipped order in Jushuitan, audit the attempt, and refresh cache."""
        action = "order.cancel"
        cleaned_reason = reason.strip()
        request_payload = {"reason": cleaned_reason}

        if not cleaned_reason:
            msg = "取消原因不能为空"
            self._record_audit(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                result_status="failed",
                error_message=msg,
            )
            raise BadRequestError(msg)

        detail = self._load_order_for_write(
            db,
            app_settings,
            o_id=o_id,
            user=user,
            action=action,
            request_payload=request_payload,
        )
        if detail.status not in _CANCEL_ALLOWED_STATUSES:
            msg = f"当前订单状态 {detail.status} 不允许取消订单"
            self._record_audit(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                result_status="failed",
                error_message=msg,
            )
            raise InvalidStateError(msg)

        await self._call_gateway_audited(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            gateway=gateway,
            operation=lambda: gateway.cancel_order(o_id=o_id, remark=cleaned_reason),
        )
        self._record_audit(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            result_status="success",
        )
        return await self._refresh_after_write(db, app_settings, o_id, gateway)
