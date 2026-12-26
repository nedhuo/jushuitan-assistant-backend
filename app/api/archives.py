"""Read-only base archive REST endpoints (/api/v1/archives/*)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import VIEWER_PLUS, require_roles
from app.db.session import get_db
from app.services.archive_service import ArchiveService

router = APIRouter(
    prefix="/api/v1/archives",
    tags=["archives"],
    dependencies=[Depends(require_roles(*VIEWER_PLUS))],
)
archive_service = ArchiveService()


@router.get("/warehouses")
def list_warehouses(db: Annotated[Session, Depends(get_db)]) -> dict[str, Any]:
    """Return cached warehouses/sub-warehouses list for warehouse switching."""
    return archive_service.get_archive(db, "warehouses")


@router.get("/logistics")
def list_logistics(db: Annotated[Session, Depends(get_db)]) -> dict[str, Any]:
    """Return cached logistics companies list for carrier switching."""
    return archive_service.get_archive(db, "logistics")


@router.get("/suppliers")
def list_suppliers(db: Annotated[Session, Depends(get_db)]) -> dict[str, Any]:
    """Return cached upstream distributor suppliers list."""
    return archive_service.get_archive(db, "suppliers")
