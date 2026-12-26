"""Internal user account management service with RBAC safeguards and audit logging."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import User, utc_now
from app.errors import BadRequestError, InvalidStateError, NotFoundError
from app.schemas.admin import CreateUserRequest, UpdateUserRequest
from app.services.audit_service import REDACTED_VALUE, AuditService
from app.services.auth_service import hash_password

ROLE_ADMIN = "admin"
_DEFAULT_AUDIT_SERVICE = AuditService()


class UserService:
    """Domain service for listing, creating, and updating internal member accounts."""

    @staticmethod
    def list_users(db: Session) -> list[User]:
        """Return all internal user accounts ordered by ID ascending."""
        return list(db.scalars(select(User).order_by(User.id.asc())).all())

    @staticmethod
    def create_user(
        db: Session,
        *,
        actor: User,
        body: CreateUserRequest,
        audit_service: AuditService | None = None,
    ) -> User:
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

        audit = audit_service or _DEFAULT_AUDIT_SERVICE
        audit.record(
            db,
            user=actor,
            action="admin.user_create",
            target_id=str(new_user.id),
            request_payload={
                "username": new_user.username,
                "role": new_user.role,
                "password": REDACTED_VALUE,
            },
            result_status="success",
        )
        return new_user

    @staticmethod
    def update_user(
        db: Session,
        *,
        actor: User,
        user_id: int,
        body: UpdateUserRequest,
        audit_service: AuditService | None = None,
    ) -> User:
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

        audit = audit_service or _DEFAULT_AUDIT_SERVICE
        audit.record(
            db,
            user=actor,
            action="admin.user_update",
            target_id=str(target.id),
            request_payload=audit_payload,
            result_status="success",
        )
        return target
