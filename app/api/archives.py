"""Base archive read REST endpoints (/api/v1/archives/*)."""

from __future__ import annotations

import json
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import VIEWER_PLUS, require_roles
from app.db.models import BaseArchiveCache
from app.db.session import get_db
from app.schemas.common import ensure_tz

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/archives", tags=["archives"])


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


def _load_archive(db: Session, archive_type: str) -> dict[str, Any]:
    row = db.get(BaseArchiveCache, archive_type)
    if row is None:
        return {"items": [], "synced_at": None}

    items = _parse_archive_items(archive_type, row.payload_json)
    synced_at = ensure_tz(row.synced_at)
    return {
        "items": items,
        "synced_at": synced_at.isoformat() if synced_at is not None else None,
    }


@router.get(
    "/warehouses",
    dependencies=[Depends(require_roles(*VIEWER_PLUS))],
)
def list_warehouses(db: Annotated[Session, Depends(get_db)]) -> dict[str, Any]:
    """Return cached warehouse list for warehouse-switching selectors."""
    return _load_archive(db, "warehouses")


@router.get(
    "/logistics",
    dependencies=[Depends(require_roles(*VIEWER_PLUS))],
)
def list_logistics(db: Annotated[Session, Depends(get_db)]) -> dict[str, Any]:
    """Return cached logistics company list for carrier selectors."""
    return _load_archive(db, "logistics")


@router.get(
    "/suppliers",
    dependencies=[Depends(require_roles(*VIEWER_PLUS))],
)
def list_suppliers(db: Annotated[Session, Depends(get_db)]) -> dict[str, Any]:
    """Return cached upstream distributor supplier list."""
    return _load_archive(db, "suppliers")
