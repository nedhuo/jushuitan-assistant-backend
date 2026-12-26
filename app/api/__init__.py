"""API routers package."""

from app.api.admin import router as admin_router
from app.api.archives import router as archives_router
from app.api.auth import router as auth_router
from app.api.dashboard import router as dashboard_router
from app.api.orders import router as orders_router
from app.api.supply import router as supply_router
from app.api.webhook import router as webhook_router

__all__ = [
    "admin_router",
    "archives_router",
    "auth_router",
    "dashboard_router",
    "orders_router",
    "supply_router",
    "webhook_router",
]
