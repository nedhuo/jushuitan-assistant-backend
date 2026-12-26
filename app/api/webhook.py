"""Thin Jushuitan inventory webhook HTTP adapter (/webhooks/jushuitan/inventory)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db.session import get_db
from app.services.webhook_service import WebhookService

router = APIRouter(prefix="/webhooks/jushuitan", tags=["webhooks"])
webhook_service = WebhookService()


def _resolve_settings(request: Request) -> Settings:
    settings: Settings | None = getattr(request.app.state, "settings", None)
    return settings if settings is not None else get_settings()


@router.post("/inventory")
async def receive_inventory_webhook(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """Receive Jushuitan inventory push (`business_sku_syn`) and delegate to WebhookService."""
    settings = _resolve_settings(request)
    raw_body = await request.body()
    result = webhook_service.process_inventory_webhook(
        db,
        settings,
        raw_body=raw_body,
        content_type=request.headers.get("content-type", ""),
        query_token=request.query_params.get("token"),
        header_token=request.headers.get("x-webhook-token"),
    )
    return JSONResponse(status_code=result.http_status, content=result.to_response_body())
