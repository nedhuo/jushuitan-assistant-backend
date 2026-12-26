"""Dashboard overview REST endpoint (/api/v1/dashboard)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import VIEWER_PLUS, get_app_settings, require_roles
from app.config import Settings
from app.db.session import get_db
from app.schemas.dashboard import DashboardResponse
from app.services.dashboard_service import DashboardService

router = APIRouter(prefix="/api/v1", tags=["dashboard"])
dashboard_service = DashboardService()


@router.get(
    "/dashboard",
    response_model=DashboardResponse,
    dependencies=[Depends(require_roles(*VIEWER_PLUS))],
)
def get_dashboard(
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> DashboardResponse:
    """Return workbench overview metrics, sync timestamps, and Jushuitan token status."""
    return dashboard_service.get_overview(db, settings)
