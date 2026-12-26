"""Incremental sync engine and cold-start backfill for Jushuitan local cache tables."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Literal

from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db.models import BaseArchiveCache, InventoryCache, SkuCache, utc_now
from app.db.session import session_scope
from app.errors import BadRequestError, JstApiError
from app.jushuitan.gateway import JushuitanGateway
from app.jushuitan.parsers import (
    format_jst_time,
    parse_jst_time,
    parse_strict_int,
    upsert_inventory_item,
    upsert_raw_order,
)
from app.services.settings_service import SettingsService
from app.services.sync.windows import (
    normalize_utc,
    resolve_sync_windows,
    validate_backfill_days,
)

logger = logging.getLogger(__name__)

DEFAULT_PAGE_SIZE = 100
MAX_PAGES_PER_WINDOW = 1000

SyncDomain = Literal["skus", "inventory", "orders"]
SyncScope = Literal["all", "inventory", "orders", "skus", "archives"]

_VALID_BACKFILL_DOMAINS: tuple[str, ...] = ("skus", "inventory", "orders")
_VALID_SYNC_SCOPES: tuple[str, ...] = ("all", "inventory", "orders", "skus", "archives")


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _opt_raw_str(value: Any) -> str | None:
    return None if value is None else str(value)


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
    return nested if isinstance(nested, dict) else payload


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
    has_next = _unwrap_data(payload).get("has_next")
    if isinstance(has_next, bool):
        return has_next
    if isinstance(has_next, str):
        return has_next.strip().lower() == "true"
    return False


def _upsert_archive(
    session: Session,
    archive_type: str,
    records: list[dict[str, Any]],
    synced_at: datetime,
) -> None:
    payload_json = json.dumps(records, ensure_ascii=False, separators=(",", ":"))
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
        fields: dict[str, Any] = {
            "i_id": _opt_str(item.get("i_id")),
            "name": _opt_raw_str(item.get("name")),
            "properties_value": _opt_raw_str(item.get("properties_value")),
            "barcode": _opt_str(raw_barcode),
            "enabled": _parse_enabled(item.get("enabled"), default=True),
            "pic_url": _opt_str(raw_pic),
            "synced_at": synced_at,
        }

        existing = seen.get(sku_id) or session.get(SkuCache, sku_id)
        if existing is None:
            existing = SkuCache(sku_id=sku_id, jst_modified=jst_modified, **fields)
            session.add(existing)
        else:
            for attr, value in fields.items():
                setattr(existing, attr, value)
            if jst_modified is not None:
                existing.jst_modified = jst_modified

        seen[sku_id] = existing
        synced_ids.add(sku_id)

    return synced_ids


def _upsert_inventory_rows(
    session: Session,
    rows: list[dict[str, Any]],
    synced_at: datetime,
) -> set[str]:
    synced_ids: set[str] = set()
    staged: dict[str, InventoryCache] = {}

    for item in rows:
        sku_id = _opt_str(item.get("sku_id"))
        if not sku_id:
            logger.warning("Skipping Jushuitan inventory row without sku_id: %r", item)
            continue

        if "qty" not in item or item["qty"] is None:
            logger.error("Jushuitan inventory row missing qty for sku_id=%s", sku_id)
            raise JstApiError(f"聚水潭库存返回缺少 qty 字段: {sku_id}")

        try:
            qty = parse_strict_int(item["qty"], field_name="qty", required=True)
            order_lock = parse_strict_int(
                item.get("order_lock"), field_name="order_lock", default=0
            )
        except ValueError as exc:
            logger.error("Invalid Jushuitan inventory numeric field for sku_id=%s", sku_id)
            raise JstApiError(f"聚水潭库存数值解析失败: {sku_id}") from exc

        upsert_inventory_item(
            session,
            sku_id=sku_id,
            qty=qty,
            order_lock=order_lock,
            jst_modified=parse_jst_time(item.get("modified")),
            synced_at=synced_at,
            staged=staged,
        )
        synced_ids.add(sku_id)

    return synced_ids


def _upsert_order_rows(
    session: Session,
    rows: list[dict[str, Any]],
    synced_at: datetime,
) -> set[int]:
    synced_ids: set[int] = set()

    for item in rows:
        try:
            parse_strict_int(item.get("o_id"), field_name="o_id", required=True)
        except ValueError:
            logger.warning("Skipping Jushuitan order row without valid o_id: %r", item)
            continue

        order = upsert_raw_order(session, item, synced_at=synced_at)
        synced_ids.add(order.o_id)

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

    async def _sync_single_window(
        self,
        *,
        fetcher: Callable[..., Awaitable[dict[str, Any]]],
        candidate_keys: tuple[str, ...],
        upserter: Callable[[Session, list[dict[str, Any]], datetime], set[Any]],
        modified_begin: str,
        modified_end: str,
        synced_ids: set[Any],
    ) -> None:
        for page_index in range(1, MAX_PAGES_PER_WINDOW + 1):
            payload = await fetcher(
                modified_begin=modified_begin,
                modified_end=modified_end,
                page_index=page_index,
                page_size=DEFAULT_PAGE_SIZE,
            )
            rows = _extract_page_items(payload, candidate_keys)
            if rows:
                synced_at = normalize_utc(self._now_fn())
                with session_scope(self._session_factory) as session:
                    synced_ids.update(upserter(session, rows, synced_at))
            if not _extract_has_next(payload):
                return

        logger.warning(
            "Reached pagination safety cap (%d pages) for window %s..%s",
            MAX_PAGES_PER_WINDOW,
            modified_begin,
            modified_end,
        )

    async def _sync_windowed_domain(
        self,
        *,
        domain: SyncDomain,
        default_initial_days: int,
        backfill_days: int | None,
        fetcher: Callable[..., Awaitable[dict[str, Any]]],
        candidate_keys: tuple[str, ...],
        upserter: Callable[[Session, list[dict[str, Any]], datetime], set[Any]],
        label: str,
    ) -> int:
        async with self._locks[domain]:
            end_time = normalize_utc(self._now_fn())
            with session_scope(self._session_factory) as session:
                existing_cursor = SettingsService.get_sync_cursor(session, domain)

            windows = resolve_sync_windows(
                now=end_time,
                existing_cursor=existing_cursor,
                default_initial_days=default_initial_days,
                backfill_days=backfill_days,
            )
            synced_ids: set[Any] = set()
            cursor_watermark = existing_cursor

            for win_start, win_end in windows:
                await self._sync_single_window(
                    fetcher=fetcher,
                    candidate_keys=candidate_keys,
                    upserter=upserter,
                    modified_begin=format_jst_time(win_start),
                    modified_end=format_jst_time(win_end),
                    synced_ids=synced_ids,
                )
                cursor_watermark = self._advance_cursor_if_newer(domain, win_end, cursor_watermark)

            self._advance_cursor_if_newer(domain, end_time, cursor_watermark)
            logger.info("Synced %d %s across %d window(s)", len(synced_ids), label, len(windows))
            return len(synced_ids)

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

            synced_at = normalize_utc(self._now_fn())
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
        return await self._sync_windowed_domain(
            domain="skus",
            default_initial_days=self._settings.sync_initial_sku_days,
            backfill_days=backfill_days,
            fetcher=self._gateway.query_skus,
            candidate_keys=("datas", "skus", "data"),
            upserter=_upsert_sku_rows,
            label="SKUs",
        )

    async def sync_inventory(self, *, backfill_days: int | None = None) -> int:
        """Incrementally sync or backfill aggregated inventory into ``inventory_cache``."""
        return await self._sync_windowed_domain(
            domain="inventory",
            default_initial_days=self._settings.sync_initial_sku_days,
            backfill_days=backfill_days,
            fetcher=self._gateway.query_inventory,
            candidate_keys=("inventorys", "datas", "data"),
            upserter=_upsert_inventory_rows,
            label="inventory records",
        )

    async def sync_orders(self, *, backfill_days: int | None = None) -> int:
        """Incrementally sync or backfill orders into ``order_cache``."""
        return await self._sync_windowed_domain(
            domain="orders",
            default_initial_days=self._settings.sync_initial_order_days,
            backfill_days=backfill_days,
            fetcher=self._gateway.query_orders,
            candidate_keys=("orders", "datas", "data"),
            upserter=_upsert_order_rows,
            label="orders",
        )

    async def backfill_history(self, domain: SyncDomain, days: int) -> int:
        """Backfill historical records for ``domain`` over the past ``days`` (1..365)."""
        validate_backfill_days(days)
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
            validate_backfill_days(backfill_days)

        if scope == "archives":
            return {"archives": await self.sync_archives()}
        if scope == "skus":
            return {"skus": await self.sync_skus(backfill_days=backfill_days)}
        if scope == "inventory":
            return {"inventory": await self.sync_inventory(backfill_days=backfill_days)}
        if scope == "orders":
            return {"orders": await self.sync_orders(backfill_days=backfill_days)}

        return {
            "archives": await self.sync_archives(),
            "skus": await self.sync_skus(backfill_days=backfill_days),
            "inventory": await self.sync_inventory(backfill_days=backfill_days),
            "orders": await self.sync_orders(backfill_days=backfill_days),
        }
