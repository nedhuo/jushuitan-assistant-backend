"""FastAPI application factory assembling REST API, Webhook, Scheduler, and /mcp."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from app.api.admin import router as admin_router
from app.api.archives import router as archives_router
from app.api.auth import router as auth_router
from app.api.dashboard import router as dashboard_router
from app.api.orders import router as orders_router
from app.api.supply import router as supply_router
from app.api.webhook import router as webhook_router
from app.config import Settings, get_settings
from app.db.base import Base, create_db_engine
from app.db.models import utc_now
from app.db.session import create_session_factory
from app.dev_seed import seed_dev_data
from app.errors import register_exception_handlers
from app.jushuitan.client import JushuitanClient
from app.jushuitan.gateway import JushuitanGateway
from app.jushuitan.token_manager import JstTokenManager
from app.mcp_server.auth import McpBearerAuthMiddleware
from app.mcp_server.server import create_mcp_server
from app.scheduler import build_scheduler
from app.schemas.common import HealthResponse, ensure_tz
from app.services.auth_service import bootstrap_admin_if_empty
from app.services.sync_service import SyncService

logger = logging.getLogger(__name__)


def create_app(
    *,
    settings: Settings | None = None,
    session_factory: sessionmaker[Session] | None = None,
    gateway: JushuitanGateway | None = None,
    start_scheduler: bool | None = None,
) -> FastAPI:
    """Build and wire the complete FastAPI application."""
    app_settings = settings or get_settings()

    engine = None
    if session_factory is None:
        engine = create_db_engine(app_settings.database_url)
        session_factory = create_session_factory(engine)

    token_manager = JstTokenManager(session_factory=session_factory, settings=app_settings)
    jst_client = JushuitanClient(settings=app_settings, token_manager=token_manager)
    jst_gateway = gateway or JushuitanGateway(jst_client)
    sync_service = SyncService(
        session_factory=session_factory,
        settings=app_settings,
        gateway=jst_gateway,
    )

    mcp_server = create_mcp_server(
        session_factory=session_factory,
        settings=app_settings,
        gateway=jst_gateway,
    )
    mcp_http_app = mcp_server.http_app(
        path="/",
        transport="streamable-http",
        stateless_http=True,
    )

    enable_scheduler = (
        app_settings.scheduler_enabled if start_scheduler is None else start_scheduler
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if engine is not None:
            Base.metadata.create_all(bind=engine)

        with session_factory() as db:
            bootstrapped = bootstrap_admin_if_empty(db, app_settings)
            if bootstrapped is not None:
                logger.info("Bootstrapped initial admin user: %s", bootstrapped.username)

        if app_settings.dev_mock_mode and app_settings.app_env.lower() == "dev":
            with session_factory() as db:
                seeded = seed_dev_data(db, app_settings)
                logger.info("DEV_MOCK_MODE seed completed: %s", seeded)

        scheduler = None
        if enable_scheduler:
            scheduler = build_scheduler(sync_service, token_manager, app_settings)
            scheduler.start()
            logger.info("Background scheduler started")

        app.state.scheduler = scheduler
        try:
            async with mcp_http_app.lifespan(app):
                yield
        finally:
            if scheduler is not None and scheduler.running:
                scheduler.shutdown(wait=False)
            await jst_client.aclose()
            await token_manager.aclose()
            if engine is not None:
                engine.dispose()

    app = FastAPI(
        title="Jushuitan Assistant Backend",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = app_settings
    app.state.session_factory = session_factory
    app.state.token_manager = token_manager
    app.state.jst_client = jst_client
    app.state.jst_gateway = jst_gateway
    app.state.sync_service = sync_service
    app.state.mcp_server = mcp_server

    register_exception_handlers(app)

    @app.get("/healthz", response_model=HealthResponse, tags=["health"])
    def healthz(request: Request) -> JSONResponse | HealthResponse:
        db_ok = True
        try:
            with request.app.state.session_factory() as db:
                db.execute(text("SELECT 1"))
        except Exception:
            logger.exception("Health check database probe failed")
            db_ok = False

        payload = HealthResponse(
            status="ok" if db_ok else "degraded",
            database="ok" if db_ok else "error",
            app_env=app_settings.app_env,
            timestamp=ensure_tz(utc_now()),
        )
        if not db_ok:
            return JSONResponse(status_code=503, content=payload.model_dump(mode="json"))
        return payload

    app.include_router(auth_router)
    app.include_router(dashboard_router)
    app.include_router(supply_router)
    app.include_router(orders_router)
    app.include_router(archives_router)
    app.include_router(admin_router)
    app.include_router(webhook_router)

    # Mount strictly read-only MCP Streamable HTTP server with isolated Bearer API key auth.
    protected_mcp_app = McpBearerAuthMiddleware(
        mcp_http_app,
        api_key_provider=lambda: app_settings.mcp_api_key,
    )
    app.mount("/mcp", protected_mcp_app)

    return app


app = create_app()
