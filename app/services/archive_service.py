"""Read service for cached Jushuitan base archives (shops, warehouses, logistics, suppliers)."""

from __future__ import annotations

import json
import logging
from typing import Any, Literal

from sqlalchemy.orm import Session

from app.db.models import BaseArchiveCache
from app.schemas.common import ensure_tz

logger = logging.getLogger(__name__)

ArchiveType = Literal["shops", "warehouses", "logistics", "suppliers"]


def _parse_archive_items(archive_type: str, payload_json: str) -> list[Any]:
    try:
        parsed = json.loads(payload_json)
    except json.JSONDecodeError:
        logger.warning("Failed to parse base_archive_cache payload for %s", archive_type)
        return []
    if not isinstance(parsed, list):
        logger.warning(
            "Expected JSON list for base_archive_cache %s, got %s",
            archive_type,
            type(parsed).__name__,
        )
        return []
    return parsed


class ArchiveService:
    """Read-only domain service for cached base archives shared by REST API and MCP."""

    @staticmethod
    def get_archive(db: Session, archive_type: ArchiveType) -> dict[str, Any]:
        """Return cached items and latest ISO 8601 sync timestamp for a single archive type."""
        row = db.get(BaseArchiveCache, archive_type)
        if row is None:
            return {"items": [], "synced_at": None}

        items = _parse_archive_items(archive_type, row.payload_json)
        synced_at = ensure_tz(row.synced_at)
        return {
            "items": items,
            "synced_at": synced_at.isoformat() if synced_at is not None else None,
        }

    @staticmethod
    def get_suppliers_and_warehouses(db: Session) -> dict[str, Any]:
        """Return cached suppliers and warehouses together with their latest sync timestamp."""
        suppliers_row = db.get(BaseArchiveCache, "suppliers")
        warehouses_row = db.get(BaseArchiveCache, "warehouses")

        suppliers = (
            _parse_archive_items("suppliers", suppliers_row.payload_json)
            if suppliers_row is not None
            else []
        )
        warehouses = (
            _parse_archive_items("warehouses", warehouses_row.payload_json)
            if warehouses_row is not None
            else []
        )

        synced_candidates = [
            ensure_tz(row.synced_at)
            for row in (suppliers_row, warehouses_row)
            if row is not None and row.synced_at is not None
        ]
        synced_at = max(synced_candidates) if synced_candidates else None
        return {
            "suppliers": suppliers,
            "warehouses": warehouses,
            "synced_at": synced_at.isoformat() if synced_at is not None else None,
        }
