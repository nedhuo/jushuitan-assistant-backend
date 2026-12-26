"""Shared FastAPI dependencies for settings, Jushuitan gateway, JWT auth, and RBAC."""

from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db.models import User
from app.db.session import get_db
from app.errors import ForbiddenError, UnauthorizedError
from app.jushuitan.gateway import JushuitanGateway
from app.services.auth_service import decode_token

ROLE_VIEWER = "viewer"
ROLE_OPERATOR = "operator"
ROLE_ADMIN = "admin"

VIEWER_PLUS = (ROLE_VIEWER, ROLE_OPERATOR, ROLE_ADMIN)
OPERATOR_PLUS = (ROLE_OPERATOR, ROLE_ADMIN)
ADMIN_ONLY = (ROLE_ADMIN,)

bearer_scheme = HTTPBearer(auto_error=False)


def get_app_settings(request: Request) -> Settings:
    """Return application settings attached to app.state, falling back to get_settings()."""
    settings: Settings | None = getattr(request.app.state, "settings", None)
    return settings if settings is not None else get_settings()


def get_jst_gateway(request: Request) -> JushuitanGateway:
    """Return the JushuitanGateway instance attached to app.state."""
    gateway: JushuitanGateway | None = getattr(request.app.state, "jst_gateway", None)
    if gateway is None:
        raise RuntimeError("JushuitanGateway is not initialized on app.state")
    return gateway


def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> User:
    """Extract and validate the Bearer access JWT and return the active User."""
    if (
        credentials is None
        or credentials.scheme.lower() != "bearer"
        or not credentials.credentials
    ):
        raise UnauthorizedError("缺少有效的登录凭证")

    payload = decode_token(credentials.credentials, settings, expected_type="access")
    user = db.get(User, int(payload["sub"]))
    if user is None or not user.is_active:
        raise UnauthorizedError("用户不存在或已被禁用")

    return user


def require_roles(*allowed_roles: str) -> Callable[..., User]:
    """Build a FastAPI dependency restricting access to the specified user roles."""
    allowed = frozenset(allowed_roles)

    def _role_guard(
        user: Annotated[User, Depends(get_current_user)],
    ) -> User:
        if user.role not in allowed:
            raise ForbiddenError("当前角色无权执行此操作")
        return user

    return _role_guard
