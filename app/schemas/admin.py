"""Pydantic schemas for admin settings, sync, token refresh, audit logs, and user management."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.auth import RoleLiteral
from app.schemas.common import AwareDatetime

SyncScopeLiteral = Literal["all", "inventory", "orders", "skus", "archives"]


class SystemSettingsResponse(BaseModel):
    """Current runtime system settings."""

    release_label: str
    low_stock_threshold: int
    supplier_overdue_hours: int


class UpdateSystemSettingsRequest(BaseModel):
    """Partial update payload for runtime system settings."""

    release_label: str | None = Field(default=None, min_length=1, max_length=64)
    low_stock_threshold: int | None = Field(default=None, ge=0, le=100000)
    supplier_overdue_hours: int | None = Field(default=None, ge=1, le=720)


class ManualSyncRequest(BaseModel):
    """Request payload for manually triggering a sync scope."""

    scope: SyncScopeLiteral
    backfill_days: int | None = Field(default=None, ge=1, le=365)


class ManualSyncResponse(BaseModel):
    """Summary returned after a manual sync completes."""

    scope: SyncScopeLiteral
    result: dict[str, Any]
    synced_at: AwareDatetime


class TokenRefreshResponse(BaseModel):
    """Token metadata returned after manually refreshing the Jushuitan access token."""

    expires_at: AwareDatetime
    remaining_days: int
    updated_at: AwareDatetime


class AuditLogItem(BaseModel):
    """Audit log entry describing a write or administrative operation."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    username: str
    action: str
    target_id: str | None = None
    request_payload: dict[str, Any]
    result_status: Literal["success", "failed", "noop"]
    error_message: str | None = None
    created_at: AwareDatetime


class CreateUserRequest(BaseModel):
    """Admin request payload for creating an internal member account."""

    username: str = Field(..., min_length=2, max_length=64)
    password: str = Field(..., min_length=8, max_length=128)
    role: RoleLiteral


class UpdateUserRequest(BaseModel):
    """Admin request payload for updating an internal member's role, status, or password."""

    role: RoleLiteral | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=8, max_length=128)
