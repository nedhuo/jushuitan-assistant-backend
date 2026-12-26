"""Shared Jushuitan timestamp, JSON, order, and inventory parsing/upsert helpers."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from app.db.models import InventoryCache, OrderCache, utc_now
from app.errors import JstApiError
from app.schemas.common import SHANGHAI_TZ

logger = logging.getLogger(__name__)
_JST_FALLBACK_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d")


def _normalize_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _dump_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _opt_str(value: Any) -> str | None:
    return (str(value).strip() or None) if value is not None else None


def _opt_raw_str(value: Any) -> str | None:
    return None if value is None else str(value)


def _first_present(raw: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        val = raw.get(key)
        if val is not None and (not isinstance(val, str) or val.strip()):
            return val
    return None


def _parse_json_list(raw_json: str, *, field_name: str) -> list[Any]:
    if not raw_json or not isinstance(raw_json, str):
        return []
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        logger.warning("Failed to parse order %s: %r", field_name, raw_json[:200])
        return []
    if not isinstance(parsed, list):
        logger.warning("Expected JSON list for order %s, got %s", field_name, type(parsed).__name__)
        return []
    return parsed


def format_jst_time(dt: datetime) -> str:
    """Format a datetime in Asia/Shanghai as ``%Y-%m-%d %H:%M:%S`` for Jushuitan APIs."""
    return _normalize_utc(dt).astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")


def parse_jst_time(value: Any) -> datetime | None:
    """Parse Jushuitan timestamp (Asia/Shanghai ``YYYY-MM-DD HH:MM:SS`` or ISO 8601) into UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=SHANGHAI_TZ)
        return dt.astimezone(UTC)
    if not isinstance(value, str):
        logger.warning("Ignoring non-string Jushuitan timestamp: %r", value)
        return None

    text = value.strip()
    if not text:
        return None
    iso_text = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    dt = None
    try:
        dt = datetime.fromisoformat(iso_text)
    except ValueError:
        for fmt in _JST_FALLBACK_FORMATS:
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        logger.warning("Ignoring unparseable Jushuitan timestamp: %r", text)
        return None
    return (dt if dt.tzinfo is not None else dt.replace(tzinfo=SHANGHAI_TZ)).astimezone(UTC)


def parse_strict_int(
    value: Any, *, field_name: str, required: bool = False, default: int = 0
) -> int:
    """Strictly parse an integer field, rejecting booleans, floats, and non-numeric strings."""
    if value is None or value == "":
        if required:
            raise ValueError(f"缺少必填字段 {field_name}")
        return default
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError as exc:
            raise ValueError(f"字段 {field_name} 不是合法整数") from exc
    raise ValueError(f"字段 {field_name} 不是合法整数")


def _parse_optional_order_int(raw: Any, *, field_name: str) -> int | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        return parse_strict_int(raw, field_name=field_name, required=True)
    except ValueError as exc:
        logger.error("Invalid integer field %s in Jushuitan order payload: %r", field_name, raw)
        raise JstApiError(f"聚水潭订单字段 {field_name} 数值解析失败") from exc


def parse_order_items(items_json: str) -> list[dict[str, Any]]:
    """Safely parse ``OrderCache.items_json`` into a list of line-item dicts."""
    return [i for i in _parse_json_list(items_json, field_name="items_json") if isinstance(i, dict)]


def parse_labels(labels_json: str) -> list[str]:
    """Safely parse ``OrderCache.labels_json`` into a list of non-empty label strings."""
    items = _parse_json_list(labels_json, field_name="labels_json")
    return [str(label).strip() for label in items if label is not None and str(label).strip()]


def normalize_raw_labels(raw_labels: Any) -> list[str]:
    """Normalize Jushuitan labels from list, JSON array string, comma string, or None."""
    if raw_labels is None:
        return []
    candidates: list[str] = []
    if isinstance(raw_labels, str):
        text = raw_labels.strip()
        if not text:
            return []
        candidates = parse_labels(text) if text.startswith("[") else text.split(",")
    elif isinstance(raw_labels, list):
        for entry in raw_labels:
            if isinstance(entry, Mapping):
                label = entry.get("name") or entry.get("label") or entry.get("tag")
                if label is not None:
                    candidates.append(str(label))
            elif entry is not None:
                candidates.append(str(entry))
    else:
        logger.warning("Ignoring unsupported Jushuitan labels value: %r", raw_labels)
        return []
    return list(dict.fromkeys(part.strip() for part in candidates if part.strip()))


def normalize_raw_order_items(raw_items: Any) -> list[dict[str, Any]]:
    """Normalize Jushuitan raw order line items from a list or JSON string."""
    items_list: list[Any] = (
        parse_order_items(raw_items)
        if isinstance(raw_items, str)
        else (raw_items if isinstance(raw_items, list) else [])
    )
    normalized: list[dict[str, Any]] = []
    for item in items_list:
        if not isinstance(item, Mapping):
            logger.warning("Skipping non-mapping order line item: %r", item)
            continue
        qty = _parse_optional_order_int(item.get("qty"), field_name="items.qty")
        entry: dict[str, Any] = {
            "sku_id": str(item.get("sku_id") or "").strip(),
            "name": str(item.get("name") or ""),
            "properties_value": _opt_raw_str(item.get("properties_value")),
            "qty": qty if qty is not None else 0,
        }
        if item.get("i_id") is not None:
            entry["i_id"] = str(item["i_id"])
        if item.get("oi_id") is not None:
            entry["oi_id"] = item["oi_id"]
        normalized.append(entry)
    return normalized


def upsert_raw_order(
    db: Session, raw: Mapping[str, Any], *, synced_at: datetime | None = None
) -> OrderCache:
    """Parse a raw Jushuitan order dict and upsert it into ``order_cache`` (flushed)."""
    o_id = _parse_optional_order_int(raw.get("o_id"), field_name="o_id")
    if o_id is None:
        logger.error("Jushuitan order payload missing o_id: %r", raw)
        raise JstApiError("聚水潭订单返回缺少 o_id 字段")

    raw_labels = raw.get("labels") if "labels" in raw else raw.get("labels_json")
    raw_items = raw.get("items") if "items" in raw else raw.get("items_json")
    fields: dict[str, Any] = {
        "so_id": _opt_str(raw.get("so_id")),
        "shop_id": _parse_optional_order_int(raw.get("shop_id"), field_name="shop_id"),
        "shop_name": _opt_raw_str(raw.get("shop_name")),
        "order_type": _opt_str(_first_present(raw, "order_type", "type")),
        "order_from": _opt_str(raw.get("order_from")),
        "status": _opt_str(raw.get("status")),
        "pay_date": parse_jst_time(raw.get("pay_date")),
        "labels_json": _dump_json(normalize_raw_labels(raw_labels)),
        "buyer_message": _opt_raw_str(raw.get("buyer_message")),
        "remark": _opt_raw_str(raw.get("remark")),
        "wms_co_id": _parse_optional_order_int(raw.get("wms_co_id"), field_name="wms_co_id"),
        "lc_id": _opt_str(raw.get("lc_id")),
        "logistics_company": _opt_raw_str(raw.get("logistics_company")),
        "l_id": _opt_str(raw.get("l_id")),
        "items_json": _dump_json(normalize_raw_order_items(raw_items)),
        "synced_at": _normalize_utc(synced_at) if synced_at is not None else utc_now(),
    }
    jst_modified = parse_jst_time(_first_present(raw, "modified", "jst_modified"))
    existing = db.get(OrderCache, o_id)
    if existing is None:
        existing = OrderCache(o_id=o_id, jst_modified=jst_modified, **fields)
        db.add(existing)
    else:
        for attr, value in fields.items():
            setattr(existing, attr, value)
        if jst_modified is not None:
            existing.jst_modified = jst_modified
    db.flush()
    return existing


def upsert_inventory_item(
    db: Session, *, sku_id: str, qty: int, order_lock: int,
    jst_modified: datetime | None, synced_at: datetime | None = None,
    staged: dict[str, InventoryCache] | None = None,
) -> InventoryCache:
    """Upsert a single SKU into ``inventory_cache`` using ``evaluate_supply`` as single truth."""
    from app.services.supply_service import evaluate_supply

    ev = evaluate_supply(qty, order_lock, low_stock_threshold=0)
    now = _normalize_utc(synced_at) if synced_at is not None else utc_now()
    existing = staged.get(sku_id) if staged is not None else None
    if existing is None:
        existing = db.get(InventoryCache, sku_id)
    if existing is None and staged is None:
        pending = getattr(db, "new", ())
        existing = next(
            (r for r in pending if isinstance(r, InventoryCache) and r.sku_id == sku_id), None
        )
    if existing is None:
        existing = InventoryCache(
            sku_id=sku_id, qty=ev.qty, order_lock=ev.order_lock,
            available=ev.available, jst_modified=jst_modified, synced_at=now,
        )
        db.add(existing)
    else:
        existing.qty, existing.order_lock, existing.available = ev.qty, ev.order_lock, ev.available
        if jst_modified is not None:
            existing.jst_modified = jst_modified
        existing.synced_at = now
    if staged is not None:
        staged[sku_id] = existing
    return existing
