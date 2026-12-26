"""Incremental sync engine and cold-start backfill for Jushuitan local cache tables."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db.models import BaseArchiveCache, InventoryCache, OrderCache, SkuCache, utc_now
from app.db.session import session_scope
from app.errors import BadRequestError, JstApiError
from app.jushuitan.gateway import JushuitanGateway
from app.schemas.common import SHANGHAI_TZ
from app.services.settings_service import SettingsService
from app.services.supply_service import evaluate_supply

logger = logging.getLogger(__name__)

DEFAULT_MAX_WINDOW_DAYS = 7
CURSOR_OVERLAP_SECONDS = 60
DEFAULT_PAGE_SIZE = 100
MAX_BACKFILL_DAYS = 365
MAX_PAGES_PER_WINDOW = 1000

SyncDomain = Literal["skus", "inventory", "orders"]
SyncScope = Literal["all", "inventory", "orders", "skus", "archives"]

_VALID_BACKFILL_DOMAINS: tuple[str, ...] = ("skus", "inventory", "orders")
_VALID_SYNC_SCOPES: tuple[str, ...] = ("all", "inventory", "orders", "skus", "archives")


def _normalize_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _dump_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text != "" else None


def _opt_raw_str(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _opt_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_enabled(value: Any, *, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value > 0
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "-1", "false", "no", "off"):
            return False
    return default


def _unwrap_data(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    nested = payload.get("data")
    if isinstance(nested, dict):
        return nested
    return payload


def _extract_page_items(
    payload: Any,
    candidate_keys: tuple[str, ...],
) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if not isinstance(payload, dict):
        return []

    container = _unwrap_data(payload)
    for key in candidate_keys:
        rows = container.get(key)
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]

    raw_data = payload.get("data")
    if isinstance(raw_data, list):
        return [row for row in raw_data if isinstance(row, dict)]
    return []


def _extract_has_next(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    container = _unwrap_data(payload)
    has_next = container.get("has_next")
    if isinstance(has_next, bool):
        return has_next
    if isinstance(has_next, str):
        return has_next.strip().lower() == "true"
    return False


def _normalize_labels(raw_labels: Any) -> list[str]:
    if raw_labels is None:
        return []
    candidates: list[str] = []
    if isinstance(raw_labels, str):
        candidates = [part.strip() for part in raw_labels.split(",")]
    elif isinstance(raw_labels, list):
        for entry in raw_labels:
            if isinstance(entry, str):
                candidates.append(entry.strip())
            elif isinstance(entry, dict):
                label = entry.get("name") or entry.get("label") or entry.get("tag")
                if label is not None:
                    candidates.append(str(label).strip())
            elif entry is not None:
                candidates.append(str(entry).strip())
    return list(dict.fromkeys(label for label in candidates if label))


def _normalize_order_items(raw_items: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_items, list):
        return []
    normalized: list[dict[str, Any]] = []
    for line in raw_items:
        if not isinstance(line, dict):
            continue
        sku_id = str(line.get("sku_id") or "").strip()
        qty = _opt_int(line.get("qty"))
        entry: dict[str, Any] = {
            "sku_id": sku_id,
            "name": str(line.get("name") or ""),
            "properties_value": _opt_raw_str(line.get("properties_value")),
            "qty": qty if qty is not None else 0,
        }
        if line.get("i_id") is not None:
            entry["i_id"] = str(line["i_id"])
        if line.get("oi_id") is not None:
            entry["oi_id"] = line["oi_id"]
        normalized.append(entry)
    return normalized


def slice_time_windows(
    start: datetime,
    end: datetime,
    max_days: int = DEFAULT_MAX_WINDOW_DAYS,
) -> list[tuple[datetime, datetime]]:
    """Split ``[start, end]`` into contiguous windows each spanning at most ``max_days``."""
    if isinstance(max_days, bool) or max_days < 1:
        raise ValueError("max_days must be a positive integer")

    if (start.tzinfo is None) != (end.tzinfo is None):
        start = _normalize_utc(start)
        end = _normalize_utc(end)

    if start > end:
        raise ValueError("start must be less than or equal to end")
    if start == end:
        return [(start, end)]

    max_span = timedelta(days=max_days)
    windows: list[tuple[datetime, datetime]] = []
    cursor = start
    while cursor < end:
        window_end = min(cursor + max_span, end)
        windows.append((cursor, window_end))
        cursor = window_end
    return windows


def format_jst_time(dt: datetime) -> str:
    """Format a datetime in Asia/Shanghai as ``%Y-%m-%d %H:%M:%S`` for Jushuitan APIs."""
    aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt
    return aware.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")


def parse_jst_time(value: str | None) -> datetime | None:
    """Parse Jushuitan timestamp (Asia/Shanghai ``YYYY-MM-DD HH:MM:SS`` or ISO 8601) into UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        aware = value if value.tzinfo is not None else value.replace(tzinfo=SHANGHAI_TZ)
        return aware.astimezone(UTC)
    if not isinstance(value, str):
        logger.warning("Ignoring non-string Jushuitan timestamp: %r", value)
        return None

    text = value.strip()
    if not text:
        return None

    iso_candidate = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    dt: datetime | None = None
    try:
        dt = datetime.fromisoformat(iso_candidate)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue

    if dt is None:
        logger.warning("Ignoring unparseable Jushuitan timestamp: %r", text)
        return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI_TZ)
    return dt.astimezone(UTC)


def _validate_backfill_days(days: int) -> None:
    if isinstance(days, bool) or days < 1 or days > MAX_BACKFILL_DAYS:
        raise BadRequestError(f"backfill_days 必须在 1 到 {MAX_BACKFILL_DAYS} 之间")


def _upsert_archive(
    session: Session,
    archive_type: str,
    records: list[dict[str, Any]],
    synced_at: datetime,
) -> None:
    payload_json = _dump_json(records)
    existing = session.get(BaseArchiveCache, archive_type)
    if existing is None:
        session.add(
            BaseArchiveCache(
                archive_type=archive_type,
                payload_json=payload_json,
                synced_at=synced_at,
            )
        )
        return
    existing.payload_json = payload_json
    existing.synced_at = synced_at


def _upsert_sku_rows(
    session: Session,
    rows: list[dict[str, Any]],
    synced_at: datetime,
) -> set[str]:
    synced_ids: set[str] = set()
    seen: dict[str, SkuCache] = {}

    for item in rows:
        sku_id = _opt_str(item.get("sku_id"))
        if not sku_id:
            logger.warning("Skipping Jushuitan SKU row without sku_id: %r", item)
            continue

        raw_barcode = (
            item.get("barcode") if item.get("barcode") is not None else item.get("sku_code")
        )
        raw_pic = item.get("pic_url") or item.get("pic") or item.get("pic_big")
        jst_modified = parse_jst_time(item.get("modified"))
        enabled = _parse_enabled(item.get("enabled"), default=True)

        existing = seen.get(sku_id) or session.get(SkuCache, sku_id)
        if existing is None:
            existing = SkuCache(
                sku_id=sku_id,
                i_id=_opt_str(item.get("i_id")),
                name=_opt_raw_str(item.get("name")),
                properties_value=_opt_raw_str(item.get("properties_value")),
                barcode=_opt_str(raw_barcode),
                enabled=enabled,
                pic_url=_opt_str(raw_pic),
                jst_modified=jst_modified,
                synced_at=synced_at,
            )
            session.add(existing)
        else:
            existing.i_id = _opt_str(item.get("i_id"))
            existing.name = _opt_raw_str(item.get("name"))
            existing.properties_value = _opt_raw_str(item.get("properties_value"))
            existing.barcode = _opt_str(raw_barcode)
            existing.enabled = enabled
            existing.pic_url = _opt_str(raw_pic)
            if jst_modified is not None:
                existing.jst_modified = jst_modified
            existing.synced_at = synced_at

        seen[sku_id] = existing
        synced_ids.add(sku_id)

    return synced_ids


def _upsert_inventory_rows(
    session: Session,
    rows: list[dict[str, Any]],
    synced_at: datetime,
) -> set[str]:
    synced_ids: set[str] = set()
    seen: dict[str, InventoryCache] = {}

    for item in rows:
        sku_id = _opt_str(item.get("sku_id"))
        if not sku_id:
            logger.warning("Skipping Jushuitan inventory row without sku_id: %r", item)
            continue

        if "qty" not in item or item["qty"] is None:
            logger.error("Jushuitan inventory row missing qty for sku_id=%s", sku_id)
            raise JstApiError(f"聚水潭库存返回缺少 qty 字段: {sku_id}")

        try:
            qty = int(item["qty"])
            raw_lock = item.get("order_lock", 0)
            order_lock = int(raw_lock) if raw_lock is not None else 0
        except (TypeError, ValueError) as exc:
            logger.error("Invalid Jushuitan inventory numeric field for sku_id=%s", sku_id)
            raise JstApiError(f"聚水潭库存数值解析失败: {sku_id}") from exc

        evaluation = evaluate_supply(qty, order_lock, low_stock_threshold=0)
        jst_modified = parse_jst_time(item.get("modified"))

        existing = seen.get(sku_id) or session.get(InventoryCache, sku_id)
        if existing is None:
            existing = InventoryCache(
                sku_id=sku_id,
                qty=evaluation.qty,
                order_lock=evaluation.order_lock,
                available=evaluation.available,
                jst_modified=jst_modified,
                synced_at=synced_at,
            )
            session.add(existing)
        else:
            existing.qty = evaluation.qty
            existing.order_lock = evaluation.order_lock
            existing.available = evaluation.available
            if jst_modified is not None:
                existing.jst_modified = jst_modified
            existing.synced_at = synced_at

        seen[sku_id] = existing
        synced_ids.add(sku_id)

    return synced_ids


def _upsert_order_rows(
    session: Session,
    rows: list[dict[str, Any]],
    synced_at: datetime,
) -> set[int]:
    synced_ids: set[int] = set()
    seen: dict[int, OrderCache] = {}

    for item in rows:
        o_id = _opt_int(item.get("o_id"))
        if o_id is None:
            logger.warning("Skipping Jushuitan order row without valid o_id: %r", item)
            continue

        raw_order_type = (
            item.get("order_type") if item.get("order_type") is not None else item.get("type")
        )
        pay_date = parse_jst_time(item.get("pay_date"))
        jst_modified = parse_jst_time(item.get("modified"))
        labels_json = _dump_json(_normalize_labels(item.get("labels")))
        items_json = _dump_json(_normalize_order_items(item.get("items")))

        existing = seen.get(o_id) or session.get(OrderCache, o_id)
        if existing is None:
            existing = OrderCache(
                o_id=o_id,
                so_id=_opt_str(item.get("so_id")),
                shop_id=_opt_int(item.get("shop_id")),
                shop_name=_opt_raw_str(item.get("shop_name")),
                order_type=_opt_str(raw_order_type),
                order_from=_opt_str(item.get("order_from")),
                status=_opt_str(item.get("status")),
                pay_date=pay_date,
                labels_json=labels_json,
                buyer_message=_opt_raw_str(item.get("buyer_message")),
                remark=_opt_raw_str(item.get("remark")),
                wms_co_id=_opt_int(item.get("wms_co_id")),
                lc_id=_opt_str(item.get("lc_id")),
                logistics_company=_opt_raw_str(item.get("logistics_company")),
                l_id=_opt_str(item.get("l_id")),
                items_json=items_json,
                jst_modified=jst_modified,
                synced_at=synced_at,
            )
            session.add(existing)
        else:
            existing.so_id = _opt_str(item.get("so_id"))
            existing.shop_id = _opt_int(item.get("shop_id"))
            existing.shop_name = _opt_raw_str(item.get("shop_name"))
            existing.order_type = _opt_str(raw_order_type)
            existing.order_from = _opt_str(item.get("order_from"))
            existing.status = _opt_str(item.get("status"))
            existing.pay_date = pay_date
            existing.labels_json = labels_json
            existing.buyer_message = _opt_raw_str(item.get("buyer_message"))
            existing.remark = _opt_raw_str(item.get("remark"))
            existing.wms_co_id = _opt_int(item.get("wms_co_id"))
            existing.lc_id = _opt_str(item.get("lc_id"))
            existing.logistics_company = _opt_raw_str(item.get("logistics_company"))
            existing.l_id = _opt_str(item.get("l_id"))
            existing.items_json = items_json
            if jst_modified is not None:
                existing.jst_modified = jst_modified
            existing.synced_at = synced_at

        seen[o_id] = existing
        synced_ids.add(o_id)

    return synced_ids


class SyncService:
    """Coordinates full archive sync, 7-day sliced cold-start backfill, and incremental sync."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        gateway: JushuitanGateway,
        *,
        now_fn: Callable[[], datetime] = utc_now,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._gateway = gateway
        self._now_fn = now_fn
        self._locks: dict[str, asyncio.Lock] = {
            "archives": asyncio.Lock(),
            "skus": asyncio.Lock(),
            "inventory": asyncio.Lock(),
            "orders": asyncio.Lock(),
        }

    async def _fetch_all_pages(
        self,
        fetcher: Callable[..., Awaitable[dict[str, Any]]],
        candidate_keys: tuple[str, ...],
        **query_kwargs: Any,
    ) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        for page_index in range(1, MAX_PAGES_PER_WINDOW + 1):
            payload = await fetcher(
                page_index=page_index,
                page_size=DEFAULT_PAGE_SIZE,
                **query_kwargs,
            )
            collected.extend(_extract_page_items(payload, candidate_keys))
            if not _extract_has_next(payload):
                return collected

        logger.warning(
            "Reached pagination safety cap (%d pages) while fetching Jushuitan records",
            MAX_PAGES_PER_WINDOW,
        )
        return collected

    def _resolve_sync_window(
        self,
        domain: SyncDomain,
        *,
        default_initial_days: int,
        backfill_days: int | None,
    ) -> tuple[datetime, datetime, datetime | None]:
        end_time = _normalize_utc(self._now_fn())
        with session_scope(self._session_factory) as session:
            existing_cursor = SettingsService.get_sync_cursor(session, domain)

        if backfill_days is not None:
            _validate_backfill_days(backfill_days)
            start_time = end_time - timedelta(days=backfill_days)
            return start_time, end_time, existing_cursor

        if existing_cursor is None:
            initial_days = max(1, default_initial_days)
            start_time = end_time - timedelta(days=initial_days)
            return start_time, end_time, None

        start_time = min(existing_cursor - timedelta(seconds=CURSOR_OVERLAP_SECONDS), end_time)
        return start_time, end_time, existing_cursor

    def _advance_cursor_if_newer(
        self,
        domain: SyncDomain,
        candidate: datetime,
        existing_cursor: datetime | None,
    ) -> datetime:
        if existing_cursor is not None and candidate < existing_cursor:
            return existing_cursor
        with session_scope(self._session_factory) as session:
            SettingsService.set_sync_cursor(session, domain, candidate)
        return candidate

    async def sync_archives(self) -> dict[str, int]:
        """Fetch all base archives and overwrite ``base_archive_cache`` rows."""
        async with self._locks["archives"]:
            shops = await self._fetch_all_pages(
                self._gateway.query_shops,
                ("datas", "shops", "data"),
            )
            warehouses = await self._fetch_all_pages(
                self._gateway.query_warehouses,
                ("datas", "warehouses", "data"),
            )
            logistics = await self._fetch_all_pages(
                self._gateway.query_logistics_companies,
                ("datas", "logistics", "logistics_companies", "data"),
            )

            suppliers: list[dict[str, Any]] | None = None
            try:
                suppliers = await self._fetch_all_pages(
                    self._gateway.query_suppliers,
                    ("datas", "suppliers", "list", "data"),
                )
            except JstApiError as exc:
                logger.warning(
                    "Suppliers archive sync failed and will be skipped without blocking "
                    "other archives: code=%s detail=%s",
                    exc.code,
                    exc.detail,
                )

            synced_at = _normalize_utc(self._now_fn())
            with session_scope(self._session_factory) as session:
                _upsert_archive(session, "shops", shops, synced_at)
                _upsert_archive(session, "warehouses", warehouses, synced_at)
                _upsert_archive(session, "logistics", logistics, synced_at)
                if suppliers is not None:
                    _upsert_archive(session, "suppliers", suppliers, synced_at)

            result = {
                "shops": len(shops),
                "warehouses": len(warehouses),
                "logistics": len(logistics),
                "suppliers": len(suppliers) if suppliers is not None else 0,
            }
            logger.info("Synced base archives: %s", result)
            return result

    async def sync_skus(self, *, backfill_days: int | None = None) -> int:
        """Incrementally sync or backfill SKU master records into ``sku_cache``."""
        async with self._locks["skus"]:
            start_time, end_time, existing_cursor = self._resolve_sync_window(
                "skus",
                default_initial_days=self._settings.sync_initial_sku_days,
                backfill_days=backfill_days,
            )
            windows = slice_time_windows(start_time, end_time, max_days=DEFAULT_MAX_WINDOW_DAYS)
            synced_ids: set[str] = set()
            cursor_watermark = existing_cursor

            for win_start, win_end in windows:
                modified_begin = format_jst_time(win_start)
                modified_end = format_jst_time(win_end)
                for page_index in range(1, MAX_PAGES_PER_WINDOW + 1):
                    payload = await self._gateway.query_skus(
                        modified_begin=modified_begin,
                        modified_end=modified_end,
                        page_index=page_index,
                        page_size=DEFAULT_PAGE_SIZE,
                    )
                    rows = _extract_page_items(payload, ("datas", "skus", "data"))
                    if rows:
                        synced_at = _normalize_utc(self._now_fn())
                        with session_scope(self._session_factory) as session:
                            synced_ids.update(_upsert_sku_rows(session, rows, synced_at))
                    if not _extract_has_next(payload):
                        break
                cursor_watermark = self._advance_cursor_if_newer("skus", win_end, cursor_watermark)

            self._advance_cursor_if_newer("skus", end_time, cursor_watermark)
            logger.info("Synced %d SKUs across %d window(s)", len(synced_ids), len(windows))
            return len(synced_ids)

    async def sync_inventory(self, *, backfill_days: int | None = None) -> int:
        """Incrementally sync or backfill aggregated inventory into ``inventory_cache``."""
        async with self._locks["inventory"]:
            start_time, end_time, existing_cursor = self._resolve_sync_window(
                "inventory",
                default_initial_days=self._settings.sync_initial_sku_days,
                backfill_days=backfill_days,
            )
            windows = slice_time_windows(start_time, end_time, max_days=DEFAULT_MAX_WINDOW_DAYS)
            synced_ids: set[str] = set()
            cursor_watermark = existing_cursor

            for win_start, win_end in windows:
                modified_begin = format_jst_time(win_start)
                modified_end = format_jst_time(win_end)
                for page_index in range(1, MAX_PAGES_PER_WINDOW + 1):
                    payload = await self._gateway.query_inventory(
                        modified_begin=modified_begin,
                        modified_end=modified_end,
                        page_index=page_index,
                        page_size=DEFAULT_PAGE_SIZE,
                    )
                    rows = _extract_page_items(payload, ("inventorys", "datas", "data"))
                    if rows:
                        synced_at = _normalize_utc(self._now_fn())
                        with session_scope(self._session_factory) as session:
                            synced_ids.update(_upsert_inventory_rows(session, rows, synced_at))
                    if not _extract_has_next(payload):
                        break
                cursor_watermark = self._advance_cursor_if_newer(
                    "inventory",
                    win_end,
                    cursor_watermark,
                )

            self._advance_cursor_if_newer("inventory", end_time, cursor_watermark)
            logger.info(
                "Synced %d inventory records across %d window(s)",
                len(synced_ids),
                len(windows),
            )
            return len(synced_ids)

    async def sync_orders(self, *, backfill_days: int | None = None) -> int:
        """Incrementally sync or backfill orders into ``order_cache``."""
        async with self._locks["orders"]:
            start_time, end_time, existing_cursor = self._resolve_sync_window(
                "orders",
                default_initial_days=self._settings.sync_initial_order_days,
                backfill_days=backfill_days,
            )
            windows = slice_time_windows(start_time, end_time, max_days=DEFAULT_MAX_WINDOW_DAYS)
            synced_ids: set[int] = set()
            cursor_watermark = existing_cursor

            for win_start, win_end in windows:
                modified_begin = format_jst_time(win_start)
                modified_end = format_jst_time(win_end)
                for page_index in range(1, MAX_PAGES_PER_WINDOW + 1):
                    payload = await self._gateway.query_orders(
                        modified_begin=modified_begin,
                        modified_end=modified_end,
                        page_index=page_index,
                        page_size=DEFAULT_PAGE_SIZE,
                    )
                    rows = _extract_page_items(payload, ("orders", "datas", "data"))
                    if rows:
                        synced_at = _normalize_utc(self._now_fn())
                        with session_scope(self._session_factory) as session:
                            synced_ids.update(_upsert_order_rows(session, rows, synced_at))
                    if not _extract_has_next(payload):
                        break
                cursor_watermark = self._advance_cursor_if_newer(
                    "orders",
                    win_end,
                    cursor_watermark,
                )

            self._advance_cursor_if_newer("orders", end_time, cursor_watermark)
            logger.info("Synced %d orders across %d window(s)", len(synced_ids), len(windows))
            return len(synced_ids)

    async def backfill_history(self, domain: SyncDomain, days: int) -> int:
        """Backfill historical records for ``domain`` over the past ``days`` (1..365)."""
        _validate_backfill_days(days)
        if domain not in _VALID_BACKFILL_DOMAINS:
            raise BadRequestError(f"不支持的回补数据域: {domain}")

        if domain == "skus":
            return await self.sync_skus(backfill_days=days)
        if domain == "inventory":
            return await self.sync_inventory(backfill_days=days)
        return await self.sync_orders(backfill_days=days)

    async def sync_scope(
        self,
        scope: SyncScope,
        *,
        backfill_days: int | None = None,
    ) -> dict[str, Any]:
        """Run synchronization for a single domain or all domains."""
        if scope not in _VALID_SYNC_SCOPES:
            raise BadRequestError(f"不支持的同步范围: {scope}")
        if backfill_days is not None:
            _validate_backfill_days(backfill_days)

        if scope == "archives":
            return {"archives": await self.sync_archives()}
        if scope == "skus":
            return {"skus": await self.sync_skus(backfill_days=backfill_days)}
        if scope == "inventory":
            return {"inventory": await self.sync_inventory(backfill_days=backfill_days)}
        if scope == "orders":
            return {"orders": await self.sync_orders(backfill_days=backfill_days)}

        archives = await self.sync_archives()
        skus = await self.sync_skus(backfill_days=backfill_days)
        inventory = await self.sync_inventory(backfill_days=backfill_days)
        orders = await self.sync_orders(backfill_days=backfill_days)
        return {
            "archives": archives,
            "skus": skus,
            "inventory": inventory,
            "orders": orders,
        }
