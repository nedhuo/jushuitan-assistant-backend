"""Admin REST endpoints (/api/v1/admin/*): settings, sync, token refresh, audit logs, and users."""

from __future__ import annotations

import logging
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import (
    ADMIN_ONLY,
    OPERATOR_PLUS,
    ROLE_ADMIN,
    get_app_settings,
    require_roles,
)
from app.config import Settings
from app.db.models import AuditLog, User, utc_now
from app.db.session import get_db
from app.errors import AppError, BadRequestError, InvalidStateError, NotFoundError
from app.jushuitan.token_manager import JstTokenManager
from app.schemas.admin import (
    AuditLogItem,
    CreateUserRequest,
    ManualSyncRequest,
    ManualSyncResponse,
    SystemSettingsResponse,
    TokenRefreshResponse,
    UpdateSystemSettingsRequest,
    UpdateUserRequest,
)
from app.schemas.auth import UserDetail
from app.schemas.common import PaginatedResponse, ensure_tz
from app.services.audit_service import REDACTED_VALUE, AuditService
from app.services.auth_service import hash_password
from app.services.settings_service import SettingsService
from app.services.sync_service import SyncService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])
audit_service = AuditService()


def _get_sync_service(request: Request) -> SyncService:
    sync_service: SyncService | None = getattr(request.app.state, "sync_service", None)
    if sync_service is None:
        raise RuntimeError("SyncService is not initialized on app.state")
    return sync_service


def _get_token_manager(request: Request) -> JstTokenManager:
    token_manager: JstTokenManager | None = getattr(request.app.state, "token_manager", None)
    if token_manager is None:
        raise RuntimeError("JstTokenManager is not initialized on app.state")
    return token_manager


def _to_audit_log_item(entry: AuditLog) -> AuditLogItem:
    return AuditLogItem(
        id=entry.id,
        user_id=entry.user_id,
        username=entry.username,
        action=entry.action,
        target_id=entry.target_id,
        request_payload=AuditService.parse_payload(entry.request_payload),
        result_status=cast(Literal["success", "failed", "noop"], entry.result_status),
        error_message=entry.error_message,
        created_at=ensure_tz(entry.created_at),
    )


def _format_error_message(exc: Exception) -> str:
    if isinstance(exc, AppError):
        return exc.message
    return str(exc) or type(exc).__name__


@router.get(
    "/settings",
    response_model=SystemSettingsResponse,
    dependencies=[Depends(require_roles(*ADMIN_ONLY))],
)
def get_system_settings(
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> SystemSettingsResponse:
    """Return effective runtime system settings."""
    runtime = SettingsService.get_runtime_settings(db, settings)
    return SystemSettingsResponse(
        release_label=runtime.release_label,
        low_stock_threshold=runtime.low_stock_threshold,
        supplier_overdue_hours=runtime.supplier_overdue_hours,
    )


@router.put("/settings", response_model=SystemSettingsResponse)
def update_system_settings(
    body: UpdateSystemSettingsRequest,
    current_user: Annotated[User, Depends(require_roles(*ADMIN_ONLY))],
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> SystemSettingsResponse:
    """Update runtime system settings and write an audit log entry."""
    runtime = SettingsService.update_runtime_settings(
        db,
        settings,
        release_label=body.release_label,
        low_stock_threshold=body.low_stock_threshold,
        supplier_overdue_hours=body.supplier_overdue_hours,
    )
    audit_service.record(
        db,
        user=current_user,
        action="admin.settings",
        target_id="system",
        request_payload=body.model_dump(exclude_none=True),
        result_status="success",
    )
    return SystemSettingsResponse(
        release_label=runtime.release_label,
        low_stock_threshold=runtime.low_stock_threshold,
        supplier_overdue_hours=runtime.supplier_overdue_hours,
    )


@router.post("/sync", response_model=ManualSyncResponse)
async def trigger_manual_sync(
    body: ManualSyncRequest,
    request: Request,
    current_user: Annotated[User, Depends(require_roles(*ADMIN_ONLY))],
    db: Annotated[Session, Depends(get_db)],
) -> ManualSyncResponse:
    """Manually trigger synchronization for a scope and record the outcome in audit logs."""
    sync_service = _get_sync_service(request)
    audit_payload = body.model_dump(exclude_none=True)
    try:
        result = await sync_service.sync_scope(body.scope, backfill_days=body.backfill_days)
    except Exception as exc:
        logger.warning(
            "Manual sync failed: scope=%s backfill_days=%s user=%s error=%s",
            body.scope,
            body.backfill_days,
            current_user.username,
            _format_error_message(exc),
        )
        audit_service.record(
            db,
            user=current_user,
            action="admin.sync",
            target_id=body.scope,
            request_payload=audit_payload,
            result_status="failed",
            error_message=_format_error_message(exc),
        )
        raise

    audit_service.record(
        db,
        user=current_user,
        action="admin.sync",
        target_id=body.scope,
        request_payload=audit_payload,
        result_status="success",
    )
    return ManualSyncResponse(
        scope=body.scope,
        result=result,
        synced_at=ensure_tz(utc_now()),
    )


@router.post("/jst-token/refresh", response_model=TokenRefreshResponse)
async def refresh_jst_token(
    request: Request,
    current_user: Annotated[User, Depends(require_roles(*ADMIN_ONLY))],
    db: Annotated[Session, Depends(get_db)],
) -> TokenRefreshResponse:
    """Force-refresh the Jushuitan OAuth access token and record an audit log entry."""
    token_manager = _get_token_manager(request)
    audit_payload = {"force": True}
    try:
        token_info = await token_manager.refresh_token(force=True)
    except Exception as exc:
        logger.warning(
            "Manual Jushuitan token refresh failed: user=%s error=%s",
            current_user.username,
            _format_error_message(exc),
        )
        audit_service.record(
            db,
            user=current_user,
            action="admin.token_refresh",
            target_id="jst_token_state",
            request_payload=audit_payload,
            result_status="failed",
            error_message=_format_error_message(exc),
        )
        raise

    audit_service.record(
        db,
        user=current_user,
        action="admin.token_refresh",
        target_id="jst_token_state",
        request_payload=audit_payload,
        result_status="success",
    )
    return TokenRefreshResponse(
        expires_at=ensure_tz(token_info.expires_at),
        remaining_days=token_info.remaining_days,
        updated_at=ensure_tz(token_info.updated_at),
    )


@router.get("/audit-logs", response_model=PaginatedResponse[AuditLogItem])
def list_audit_logs(
    current_user: Annotated[User, Depends(require_roles(*OPERATOR_PLUS))],
    db: Annotated[Session, Depends(get_db)],
    action: str | None = None,
    target_id: str | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> PaginatedResponse[AuditLogItem]:
    """Return paginated audit logs (operators see only own records; admins see all)."""
    rows, total = audit_service.list_logs(
        db,
        current_user=current_user,
        action=action,
        target_id=target_id,
        page=page,
        page_size=page_size,
    )
    return PaginatedResponse[AuditLogItem](
        items=[_to_audit_log_item(row) for row in rows],
        page=page,
        page_size=page_size,
        total=total,
        has_more=(page * page_size) < total,
    )


@router.get(
    "/users",
    response_model=list[UserDetail],
    dependencies=[Depends(require_roles(*ADMIN_ONLY))],
)
def list_users(
    db: Annotated[Session, Depends(get_db)],
) -> list[UserDetail]:
    """List all internal user accounts ordered by ID ascending."""
    users = list(db.scalars(select(User).order_by(User.id.asc())).all())
    return [UserDetail.model_validate(user) for user in users]


@router.post(
    "/users",
    response_model=UserDetail,
    status_code=status.HTTP_201_CREATED,
)
def create_user(
    body: CreateUserRequest,
    current_user: Annotated[User, Depends(require_roles(*ADMIN_ONLY))],
    db: Annotated[Session, Depends(get_db)],
) -> UserDetail:
    """Create a new internal team member account and write a redacted audit log."""
    username = body.username.strip()
    if len(username) < 2:
        raise BadRequestError("用户名长度不能少于 2 个字符")

    existing = db.scalar(select(User).where(User.username == username))
    if existing is not None:
        raise InvalidStateError("用户名已存在")

    new_user = User(
        username=username,
        password_hash=hash_password(body.password),
        role=body.role,
        is_active=True,
        created_at=utc_now(),
    )
    db.add(new_user)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise InvalidStateError("用户名已存在") from exc
    db.refresh(new_user)

    audit_service.record(
        db,
        user=current_user,
        action="admin.user_create",
        target_id=str(new_user.id),
        request_payload={
            "username": new_user.username,
            "role": new_user.role,
            "password": REDACTED_VALUE,
        },
        result_status="success",
    )
    return UserDetail.model_validate(new_user)


@router.patch("/users/{user_id}", response_model=UserDetail)
def update_user(
    user_id: int,
    body: UpdateUserRequest,
    current_user: Annotated[User, Depends(require_roles(*ADMIN_ONLY))],
    db: Annotated[Session, Depends(get_db)],
) -> UserDetail:
    """Update a user's role, active status, or password with last-active-admin protection."""
    target = db.get(User, user_id)
    if target is None:
        raise NotFoundError(f"用户不存在: {user_id}")

    would_deactivate = body.is_active is False
    would_demote = body.role is not None and body.role != ROLE_ADMIN
    if target.role == ROLE_ADMIN and target.is_active and (would_deactivate or would_demote):
        other_active_admins = (
            db.scalar(
                select(func.count())
                .select_from(User)
                .where(
                    User.role == ROLE_ADMIN,
                    User.is_active.is_(True),
                    User.id != target.id,
                )
            )
            or 0
        )
        if other_active_admins < 1:
            raise InvalidStateError("系统至少需要保留一名启用状态的管理员")

    if body.role is not None:
        target.role = body.role
    if body.is_active is not None:
        target.is_active = body.is_active
    if body.password is not None:
        target.password_hash = hash_password(body.password)

    db.add(target)
    db.commit()
    db.refresh(target)

    audit_payload: dict[str, Any] = body.model_dump(exclude_none=True)
    if "password" in audit_payload:
        audit_payload["password"] = REDACTED_VALUE

    audit_service.record(
        db,
        user=current_user,
        action="admin.user_update",
        target_id=str(target.id),
        request_payload=audit_payload,
        result_status="success",
    )
    return UserDetail.model_validate(target)
