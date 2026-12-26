"""APScheduler 3.x background job registration for periodic sync and token refresh."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.config import Settings
from app.errors import AppError
from app.jushuitan.token_manager import JstTokenManager
from app.services.sync_service import SyncService

logger = logging.getLogger(__name__)

JOB_SYNC_ARCHIVES = "sync_archives"
JOB_SYNC_SKUS = "sync_skus"
JOB_SYNC_INVENTORY = "sync_inventory"
JOB_SYNC_ORDERS = "sync_orders"
JOB_REFRESH_JST_TOKEN = "refresh_jst_token"


async def _run_guarded(job_name: str, action: Callable[[], Awaitable[Any]]) -> None:
    """Execute a scheduled coroutine while isolating errors so the scheduler loop stays healthy."""
    try:
        await action()
    except AppError as exc:
        logger.warning(
            "Scheduled job %s failed with domain error: code=%s detail=%s",
            job_name,
            exc.code,
            exc.detail,
        )
    except Exception:
        logger.exception("Scheduled job %s failed with unexpected error", job_name)


def build_scheduler(
    sync_service: SyncService,
    token_manager: JstTokenManager,
    settings: Settings,
) -> AsyncIOScheduler:
    """Create and configure the APScheduler instance with all periodic sync/token jobs.

    Callers should check ``settings.scheduler_enabled`` before calling ``scheduler.start()``.
    """
    scheduler = AsyncIOScheduler(
        timezone=UTC,
        job_defaults={"coalesce": True, "max_instances": 1},
    )

    async def _job_sync_archives() -> None:
        await _run_guarded(JOB_SYNC_ARCHIVES, sync_service.sync_archives)

    async def _job_sync_skus() -> None:
        await _run_guarded(JOB_SYNC_SKUS, sync_service.sync_skus)

    async def _job_sync_inventory() -> None:
        await _run_guarded(JOB_SYNC_INVENTORY, sync_service.sync_inventory)

    async def _job_sync_orders() -> None:
        await _run_guarded(JOB_SYNC_ORDERS, sync_service.sync_orders)

    async def _job_refresh_jst_token() -> None:
        await _run_guarded(JOB_REFRESH_JST_TOKEN, token_manager.refresh_if_needed)

    scheduler.add_job(
        _job_sync_archives,
        trigger="interval",
        hours=6,
        id=JOB_SYNC_ARCHIVES,
        coalesce=True,
        max_instances=1,
        replace_existing=True,
    )
    scheduler.add_job(
        _job_sync_skus,
        trigger="interval",
        minutes=10,
        id=JOB_SYNC_SKUS,
        coalesce=True,
        max_instances=1,
        replace_existing=True,
    )
    scheduler.add_job(
        _job_sync_inventory,
        trigger="interval",
        minutes=3,
        id=JOB_SYNC_INVENTORY,
        coalesce=True,
        max_instances=1,
        replace_existing=True,
    )
    scheduler.add_job(
        _job_sync_orders,
        trigger="interval",
        minutes=2,
        id=JOB_SYNC_ORDERS,
        coalesce=True,
        max_instances=1,
        replace_existing=True,
    )
    scheduler.add_job(
        _job_refresh_jst_token,
        trigger="interval",
        hours=12,
        id=JOB_REFRESH_JST_TOKEN,
        coalesce=True,
        max_instances=1,
        replace_existing=True,
    )

    logger.debug(
        "Configured scheduler with %d jobs (scheduler_enabled=%s)",
        len(scheduler.get_jobs()),
        settings.scheduler_enabled,
    )
    return scheduler
