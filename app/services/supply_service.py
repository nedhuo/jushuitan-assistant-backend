"""Single source of truth for SKU supply evaluation, inventory queries, and realtime refresh."""

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import InventoryCache, OrderCache, SkuCache, utc_now
from app.errors import BadRequestError, JstApiError, NotFoundError
from app.schemas.common import SHANGHAI_TZ, PaginatedResponse, ensure_tz
from app.schemas.supply import (
    CheckSupplyResponse,
    OutOfStockListResponse,
    RelatedOrderBrief,
    StockStatusFilter,
    SupplySkuDetail,
    SupplySkuItem,
)
from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)

MAX_REALTIME_SKU_BATCH = 20
MAX_OUT_OF_STOCK_LIMIT = 200
MAX_PAGE_SIZE = 200
UNSHIPPED_ORDER_STATUSES: tuple[str, ...] = (
    "WaitConfirm",
    "Question",
    "WaitOuterSent",
    "Delivering",
)
_VALID_STOCK_STATUSES: tuple[str, ...] = ("all", "in_stock", "low_stock", "out_of_stock")
_VALID_OUT_OF_STOCK_MODES: tuple[str, ...] = ("out_of_stock", "low_stock")


@dataclass(frozen=True, slots=True)
class SupplyEvaluation:
    """Result of evaluating aggregated SKU supply under the single business formula."""

    qty: int
    order_lock: int
    available: int
    in_stock: bool
    low_stock: bool


def evaluate_supply(
    qty: int,
    order_lock: int,
    low_stock_threshold: int,
) -> SupplyEvaluation:
    """Evaluate SKU availability strictly from physical qty minus order_lock.

    Formula (AGENTS.md Rule #1):
    - ``available = qty - order_lock``
    - ``in_stock = available > 0``
    - ``low_stock = 0 < available <= low_stock_threshold``

    Never includes ``virtual_qty``, never includes ``purchase_qty``, never splits by warehouse.
    """
    available = qty - order_lock
    return SupplyEvaluation(
        qty=qty,
        order_lock=order_lock,
        available=available,
        in_stock=available > 0,
        low_stock=0 < available <= low_stock_threshold,
    )


def evaluate_inventory_map(
    db: Session,
    sku_ids: Sequence[str],
    low_stock_threshold: int,
) -> dict[str, tuple[SupplyEvaluation, datetime]]:
    """Batch-evaluate cached inventory for ``sku_ids`` (reused by order line-item tagging).

    SKUs missing from ``inventory_cache`` are omitted rather than fabricated as zero.
    """
    unique_ids = list(dict.fromkeys(sku_id for sku_id in sku_ids if sku_id))
    if not unique_ids:
        return {}

    rows = db.scalars(
        select(InventoryCache).where(InventoryCache.sku_id.in_(unique_ids))
    ).all()
    return {
        row.sku_id: (
            evaluate_supply(row.qty, row.order_lock, low_stock_threshold),
            row.synced_at,
        )
        for row in rows
    }


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_keyword_filter(keyword: str) -> ColumnElement[bool]:
    pattern = f"%{_escape_like(keyword)}%"
    return or_(
        SkuCache.sku_id.ilike(pattern, escape="\\"),
        SkuCache.i_id.ilike(pattern, escape="\\"),
        SkuCache.name.ilike(pattern, escape="\\"),
        SkuCache.barcode.ilike(pattern, escape="\\"),
    )


def _build_supply_sku_item(
    sku: SkuCache | None,
    inventory: InventoryCache | None,
    low_stock_threshold: int,
) -> SupplySkuItem:
    if sku is None and inventory is None:
        raise ValueError("Either sku or inventory must be provided")

    sku_id = sku.sku_id if sku is not None else inventory.sku_id  # type: ignore[union-attr]
    evaluation = (
        evaluate_supply(inventory.qty, inventory.order_lock, low_stock_threshold)
        if inventory is not None
        else None
    )

    return SupplySkuItem(
        sku_id=sku_id,
        i_id=sku.i_id if sku is not None else None,
        name=sku.name if sku is not None and sku.name is not None else "",
        properties_value=sku.properties_value if sku is not None else None,
        barcode=sku.barcode if sku is not None else None,
        enabled=sku.enabled if sku is not None else True,
        pic_url=sku.pic_url if sku is not None else None,
        qty=evaluation.qty if evaluation is not None else None,
        order_lock=evaluation.order_lock if evaluation is not None else None,
        available=evaluation.available if evaluation is not None else None,
        in_stock=evaluation.in_stock if evaluation is not None else None,
        low_stock=evaluation.low_stock if evaluation is not None else None,
        synced_at=ensure_tz(inventory.synced_at) if inventory is not None else None,
    )


def _extract_inventory_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if not isinstance(payload, dict):
        return []
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    rows = data.get("inventorys") or data.get("datas") or []
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _parse_jst_datetime(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo is not None else raw.replace(tzinfo=SHANGHAI_TZ)
        return dt.astimezone(UTC)
    if not isinstance(raw, str):
        logger.warning("Ignoring non-string Jushuitan modified timestamp: %r", raw)
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        logger.warning("Ignoring unparseable Jushuitan modified timestamp: %r", text)
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI_TZ)
    return dt.astimezone(UTC)


def _upsert_inventory_payload(
    db: Session,
    payload: Any,
    now: datetime,
) -> list[InventoryCache]:
    rows = _extract_inventory_rows(payload)
    upserted: list[InventoryCache] = []

    for item in rows:
        raw_sku_id = item.get("sku_id")
        if raw_sku_id is None or not str(raw_sku_id).strip():
            logger.warning("Skipping Jushuitan inventory row without sku_id: %r", item)
            continue

        sku_id = str(raw_sku_id).strip()
        if "qty" not in item or item["qty"] is None:
            logger.error("Jushuitan inventory row missing qty for sku_id=%s: %r", sku_id, item)
            raise JstApiError(f"聚水潭库存返回缺少 qty 字段: {sku_id}")

        try:
            qty = int(item["qty"])
            raw_lock = item.get("order_lock", 0)
            order_lock = int(raw_lock) if raw_lock is not None else 0
        except (TypeError, ValueError) as exc:
            logger.error(
                "Invalid Jushuitan inventory numeric field for sku_id=%s: %r",
                sku_id,
                item,
            )
            raise JstApiError(f"聚水潭库存数值解析失败: {sku_id}") from exc

        evaluation = evaluate_supply(qty, order_lock, low_stock_threshold=0)
        jst_modified = _parse_jst_datetime(item.get("modified"))

        existing = db.get(InventoryCache, sku_id)
        if existing is None:
            existing = InventoryCache(
                sku_id=sku_id,
                qty=evaluation.qty,
                order_lock=evaluation.order_lock,
                available=evaluation.available,
                jst_modified=jst_modified,
                synced_at=now,
            )
            db.add(existing)
        else:
            existing.qty = evaluation.qty
            existing.order_lock = evaluation.order_lock
            existing.available = evaluation.available
            if jst_modified is not None:
                existing.jst_modified = jst_modified
            existing.synced_at = now
        upserted.append(existing)

    if upserted:
        db.commit()
    return upserted


def _find_related_unshipped_orders(db: Session, sku_id: str) -> list[RelatedOrderBrief]:
    stmt = (
        select(OrderCache)
        .where(
            OrderCache.status.in_(UNSHIPPED_ORDER_STATUSES),
            OrderCache.items_json.contains(sku_id),
        )
        .order_by(OrderCache.pay_date.desc().nullslast(), OrderCache.o_id.desc())
    )
    candidates = db.scalars(stmt).all()
    related: list[RelatedOrderBrief] = []

    for order in candidates:
        try:
            raw_items = json.loads(order.items_json)
        except json.JSONDecodeError:
            logger.error("Invalid items_json on order o_id=%s", order.o_id)
            continue
        if not isinstance(raw_items, list):
            continue

        matched_qty = 0
        matched = False
        for line in raw_items:
            if not isinstance(line, dict):
                continue
            if str(line.get("sku_id", "")) != sku_id:
                continue
            matched = True
            matched_qty += int(line.get("qty", 0))

        if not matched:
            continue

        related.append(
            RelatedOrderBrief(
                o_id=order.o_id,
                so_id=order.so_id or "",
                status=order.status or "",
                qty=matched_qty,
                pay_date=ensure_tz(order.pay_date),
            )
        )

    return related


class SupplyService:
    """Business service for SKU supply search, detail inspection, and realtime calibration."""

    @staticmethod
    def list_skus(
        db: Session,
        app_settings: Settings,
        *,
        keyword: str | None = None,
        stock_status: StockStatusFilter = "all",
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedResponse[SupplySkuItem]:
        """Paginate cached SKUs joined with cached inventory and evaluated supply flags."""
        if page < 1:
            raise BadRequestError("page 必须大于或等于 1")
        if page_size < 1 or page_size > MAX_PAGE_SIZE:
            raise BadRequestError(f"page_size 必须在 1 到 {MAX_PAGE_SIZE} 之间")
        if stock_status not in _VALID_STOCK_STATUSES:
            raise BadRequestError(f"不支持的 stock_status: {stock_status}")

        runtime = SettingsService.get_runtime_settings(db, app_settings)
        threshold = runtime.low_stock_threshold

        filters: list[ColumnElement[bool]] = []
        if keyword is not None and keyword.strip():
            filters.append(_build_keyword_filter(keyword.strip()))

        if stock_status == "in_stock":
            filters.append(InventoryCache.available > 0)
        elif stock_status == "low_stock":
            filters.append(InventoryCache.available > 0)
            filters.append(InventoryCache.available <= threshold)
        elif stock_status == "out_of_stock":
            filters.append(InventoryCache.available <= 0)

        count_stmt = (
            select(func.count(SkuCache.sku_id))
            .select_from(SkuCache)
            .outerjoin(InventoryCache, SkuCache.sku_id == InventoryCache.sku_id)
            .where(*filters)
        )
        total = int(db.scalar(count_stmt) or 0)

        data_stmt = (
            select(SkuCache, InventoryCache)
            .outerjoin(InventoryCache, SkuCache.sku_id == InventoryCache.sku_id)
            .where(*filters)
            .order_by(SkuCache.sku_id.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = db.execute(data_stmt).all()
        items = [_build_supply_sku_item(sku, inv, threshold) for sku, inv in rows]

        return PaginatedResponse[SupplySkuItem](
            items=items,
            page=page,
            page_size=page_size,
            total=total,
            has_more=(page * page_size) < total,
        )

    @staticmethod
    def get_sku_detail(
        db: Session,
        app_settings: Settings,
        sku_id: str,
    ) -> SupplySkuDetail:
        """Return SKU supply details together with related unshipped orders."""
        normalized_sku_id = sku_id.strip()
        if not normalized_sku_id:
            raise BadRequestError("sku_id 不能为空")

        sku = db.get(SkuCache, normalized_sku_id)
        inventory = db.get(InventoryCache, normalized_sku_id)
        if sku is None and inventory is None:
            raise NotFoundError(f"SKU {normalized_sku_id} 不存在")

        runtime = SettingsService.get_runtime_settings(db, app_settings)
        base_item = _build_supply_sku_item(sku, inventory, runtime.low_stock_threshold)
        related_orders = _find_related_unshipped_orders(db, normalized_sku_id)

        return SupplySkuDetail(
            **base_item.model_dump(),
            related_orders=related_orders,
        )

    @staticmethod
    def list_out_of_stock(
        db: Session,
        app_settings: Settings,
        *,
        mode: Literal["out_of_stock", "low_stock"] = "out_of_stock",
        limit: int = 50,
    ) -> OutOfStockListResponse:
        """Return out-of-stock or low-stock SKUs ordered by lowest available quantity first."""
        if mode not in _VALID_OUT_OF_STOCK_MODES:
            raise BadRequestError(f"不支持的查询模式: {mode}")
        if isinstance(limit, bool) or limit < 1 or limit > MAX_OUT_OF_STOCK_LIMIT:
            raise BadRequestError(f"limit 必须在 1 到 {MAX_OUT_OF_STOCK_LIMIT} 之间")

        runtime = SettingsService.get_runtime_settings(db, app_settings)
        threshold = runtime.low_stock_threshold

        filters: list[ColumnElement[bool]] = []
        if mode == "out_of_stock":
            filters.append(InventoryCache.available <= 0)
        else:
            filters.append(InventoryCache.available > 0)
            filters.append(InventoryCache.available <= threshold)

        count_stmt = (
            select(func.count(InventoryCache.sku_id))
            .select_from(InventoryCache)
            .where(*filters)
        )
        total = int(db.scalar(count_stmt) or 0)

        data_stmt = (
            select(InventoryCache, SkuCache)
            .outerjoin(SkuCache, InventoryCache.sku_id == SkuCache.sku_id)
            .where(*filters)
            .order_by(InventoryCache.available.asc(), InventoryCache.sku_id.asc())
            .limit(limit)
        )
        rows = db.execute(data_stmt).all()
        items = [_build_supply_sku_item(sku, inv, threshold) for inv, sku in rows]

        return OutOfStockListResponse(
            mode=mode,
            total=total,
            items=items,
        )

    @staticmethod
    async def check_supply(
        db: Session,
        app_settings: Settings,
        *,
        sku_ids: list[str] | None = None,
        keyword: str | None = None,
        realtime: bool = False,
        gateway: Any | None = None,
    ) -> CheckSupplyResponse:
        """Check supply from local cache or perform a bounded realtime Jushuitan lookup."""
        normalized_sku_ids = (
            list(dict.fromkeys(s.strip() for s in sku_ids if s and s.strip()))
            if sku_ids is not None
            else []
        )
        normalized_keyword = keyword.strip() if keyword and keyword.strip() else None

        runtime = SettingsService.get_runtime_settings(db, app_settings)
        threshold = runtime.low_stock_threshold

        if realtime:
            if not normalized_sku_ids:
                raise BadRequestError("realtime=True 时必须提供非空的 sku_ids")
            if (
                sku_ids is not None
                and len(sku_ids) > MAX_REALTIME_SKU_BATCH
            ) or len(normalized_sku_ids) > MAX_REALTIME_SKU_BATCH:
                raise BadRequestError(
                    f"realtime=True 单次最多查询 {MAX_REALTIME_SKU_BATCH} 个 SKU"
                )
            if gateway is None:
                raise BadRequestError("realtime=True 需要配置聚水潭网关客户端")

            payload = await gateway.query_inventory(sku_ids=normalized_sku_ids)
            _upsert_inventory_payload(db, payload, utc_now())
            items = _load_items_by_sku_ids(db, normalized_sku_ids, threshold)
            return CheckSupplyResponse(items=items, checked_at=ensure_tz(utc_now()))

        if not normalized_sku_ids and not normalized_keyword:
            raise BadRequestError("sku_ids 与 keyword 不能同时为空")

        if normalized_sku_ids and not normalized_keyword:
            items = _load_items_by_sku_ids(db, normalized_sku_ids, threshold)
            return CheckSupplyResponse(items=items, checked_at=ensure_tz(utc_now()))

        filters: list[ColumnElement[bool]] = [_build_keyword_filter(normalized_keyword)]  # type: ignore[arg-type]
        if normalized_sku_ids:
            filters.append(SkuCache.sku_id.in_(normalized_sku_ids))

        stmt = (
            select(SkuCache, InventoryCache)
            .outerjoin(InventoryCache, SkuCache.sku_id == InventoryCache.sku_id)
            .where(*filters)
            .order_by(SkuCache.sku_id.asc())
        )
        rows = db.execute(stmt).all()
        items = [_build_supply_sku_item(sku, inv, threshold) for sku, inv in rows]

        if normalized_sku_ids:
            found_ids = {item.sku_id for item in items}
            missing_ids = [sid for sid in normalized_sku_ids if sid not in found_ids]
            if missing_ids:
                kw_lower = normalized_keyword.lower()  # type: ignore[union-attr]
                inv_only_rows = db.scalars(
                    select(InventoryCache).where(InventoryCache.sku_id.in_(missing_ids))
                ).all()
                for inv in inv_only_rows:
                    if kw_lower in inv.sku_id.lower():
                        items.append(_build_supply_sku_item(None, inv, threshold))

        return CheckSupplyResponse(items=items, checked_at=ensure_tz(utc_now()))

    @staticmethod
    async def refresh_sku_inventory(
        db: Session,
        app_settings: Settings,
        sku_id: str,
        gateway: Any,
    ) -> SupplySkuItem:
        """Fetch live inventory for a single SKU from Jushuitan, upsert cache, and return item."""
        normalized_sku_id = sku_id.strip()
        if not normalized_sku_id:
            raise BadRequestError("sku_id 不能为空")
        if gateway is None:
            raise BadRequestError("刷新实时库存需要聚水潭网关客户端")

        payload = await gateway.query_inventory(sku_ids=[normalized_sku_id])
        _upsert_inventory_payload(db, payload, utc_now())

        sku = db.get(SkuCache, normalized_sku_id)
        inventory = db.get(InventoryCache, normalized_sku_id)
        if sku is None and inventory is None:
            raise NotFoundError(f"SKU {normalized_sku_id} 不存在")

        runtime = SettingsService.get_runtime_settings(db, app_settings)
        return _build_supply_sku_item(sku, inventory, runtime.low_stock_threshold)


def _load_items_by_sku_ids(
    db: Session,
    sku_ids: Sequence[str],
    low_stock_threshold: int,
) -> list[SupplySkuItem]:
    skus = {
        row.sku_id: row
        for row in db.scalars(select(SkuCache).where(SkuCache.sku_id.in_(sku_ids))).all()
    }
    inventories = {
        row.sku_id: row
        for row in db.scalars(
            select(InventoryCache).where(InventoryCache.sku_id.in_(sku_ids))
        ).all()
    }
    items: list[SupplySkuItem] = []
    for sku_id in sku_ids:
        sku = skus.get(sku_id)
        inv = inventories.get(sku_id)
        if sku is None and inv is None:
            continue
        items.append(_build_supply_sku_item(sku, inv, low_stock_threshold))
    return items
