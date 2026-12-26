"""Audit log persistence, sensitive payload redaction, and RBAC-scoped queries."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any, Literal

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

from app.db.models import AuditLog, User, utc_now
from app.errors import BadRequestError, ForbiddenError

logger = logging.getLogger(__name__)

SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "old_password",
        "new_password",
        "password_hash",
        "access_token",
        "refresh_token",
        "app_secret",
        "mcp_api_key",
        "jwt_secret_key",
    }
)
REDACTED_VALUE = "[REDACTED]"
MAX_PAGE_SIZE = 200
AuditResultStatus = Literal["success", "failed", "noop"]
_VALID_RESULT_STATUSES: frozenset[str] = frozenset({"success", "failed", "noop"})


def sanitize_payload(payload: Mapping[str, Any] | Any) -> Any:
    """Recursively replace values of sensitive keys with ``[REDACTED]`` without mutating input."""
    if isinstance(payload, Mapping):
        sanitized: dict[str, Any] = {}
        for key, value in payload.items():
            key_str = str(key)
            if key_str.lower() in SENSITIVE_KEYS:
                sanitized[key_str] = REDACTED_VALUE
            else:
                sanitized[key_str] = sanitize_payload(value)
        return sanitized
    if isinstance(payload, list):
        return [sanitize_payload(item) for item in payload]
    if isinstance(payload, tuple):
        return tuple(sanitize_payload(item) for item in payload)
    return payload


def parse_payload(request_payload: str) -> dict[str, Any]:
    """Parse a stored JSON ``request_payload`` string back into a dictionary."""
    if not request_payload or not isinstance(request_payload, str):
        return {}
    try:
        parsed = json.loads(request_payload)
    except json.JSONDecodeError:
        logger.warning("Failed to parse audit request_payload: %r", request_payload[:200])
        return {}
    if not isinstance(parsed, dict):
        logger.warning(
            "Expected JSON object for audit request_payload, got %s",
            type(parsed).__name__,
        )
        return {}
    return parsed


class AuditService:
    """Service for recording immutable audit entries and querying them with row-level RBAC."""

    def record(
        self,
        db: Session,
        *,
        user: User,
        action: str,
        target_id: str | None,
        request_payload: Mapping[str, Any],
        result_status: AuditResultStatus,
        error_message: str | None = None,
    ) -> AuditLog:
        """Persist a sanitized audit log entry and commit immediately."""
        if result_status not in _VALID_RESULT_STATUSES:
            raise BadRequestError(f"不支持的审计结果状态: {result_status}")

        sanitized_payload = sanitize_payload(request_payload)
        serialized_payload = json.dumps(sanitized_payload, ensure_ascii=False, default=str)

        entry = AuditLog(
            user_id=user.id,
            username=user.username,
            action=action,
            target_id=target_id,
            request_payload=serialized_payload,
            result_status=result_status,
            error_message=error_message,
            created_at=utc_now(),
        )
        db.add(entry)
        db.commit()
        db.refresh(entry)
        return entry

    def list_logs(
        self,
        db: Session,
        *,
        current_user: User,
        action: str | None = None,
        target_id: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[AuditLog], int]:
        """Return paginated audit logs enforcing row-level RBAC isolation."""
        filters: list[ColumnElement[bool]] = []
        if current_user.role == "admin":
            pass
        elif current_user.role == "operator":
            filters.append(AuditLog.user_id == current_user.id)
        else:
            raise ForbiddenError("当前角色无权查看审计日志")

        if page < 1:
            raise BadRequestError("page 必须大于或等于 1")
        if page_size < 1 or page_size > MAX_PAGE_SIZE:
            raise BadRequestError(f"page_size 必须在 1 到 {MAX_PAGE_SIZE} 之间")

        if action is not None and action.strip():
            filters.append(AuditLog.action == action.strip())
        if target_id is not None and target_id.strip():
            filters.append(AuditLog.target_id == target_id.strip())

        total = db.scalar(select(func.count()).select_from(AuditLog).where(*filters)) or 0
        stmt = (
            select(AuditLog)
            .where(*filters)
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = list(db.scalars(stmt).all())
        return rows, int(total)

    @staticmethod
    def parse_payload(request_payload: str) -> dict[str, Any]:
        """Parse a stored JSON ``request_payload`` string back into a dictionary."""
        return parse_payload(request_payload)
