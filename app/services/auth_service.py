"""Authentication service: Argon2id password hashing, HS256 JWTs, and admin bootstrap."""

import hmac
import logging
from datetime import timedelta
from typing import Any, Literal

import jwt
from pwdlib import PasswordHash
from pwdlib.exceptions import PwdlibError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import User, utc_now
from app.errors import BadRequestError, UnauthorizedError
from app.schemas.auth import AccessTokenResponse, TokenResponse, UserPublic

logger = logging.getLogger(__name__)

_JWT_ALGORITHM = "HS256"
_WEAK_DEFAULT_ADMIN_PASSWORDS = frozenset({"", "change-me-admin-password"})
_password_hash = PasswordHash.recommended()


def hash_password(plain: str) -> str:
    """Hash a plaintext password with Argon2id (pwdlib recommended defaults)."""
    return _password_hash.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    """Verify a plaintext password against an Argon2id hash."""
    if not plain or not hashed:
        return False
    try:
        return _password_hash.verify(plain, hashed)
    except (PwdlibError, ValueError):
        return False


def create_access_token(user: User, settings: Settings) -> str:
    """Issue a signed HS256 access JWT for an authenticated App user."""
    now = utc_now()
    payload: dict[str, Any] = {
        "sub": str(user.id),
        "username": user.username,
        "role": user.role,
        "type": "access",
        "iat": now,
        "exp": now + timedelta(minutes=settings.jwt_access_expire_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=_JWT_ALGORITHM)


def create_refresh_token(user: User, settings: Settings) -> str:
    """Issue a signed HS256 refresh JWT for renewing App access tokens."""
    now = utc_now()
    payload: dict[str, Any] = {
        "sub": str(user.id),
        "type": "refresh",
        "iat": now,
        "exp": now + timedelta(days=settings.jwt_refresh_expire_days),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=_JWT_ALGORITHM)


def decode_token(
    token: str,
    settings: Settings,
    *,
    expected_type: Literal["access", "refresh"],
) -> dict[str, Any]:
    """Decode and validate an HS256 App JWT, rejecting invalid, expired, or MCP tokens."""
    cleaned = token.strip()
    if not cleaned:
        raise UnauthorizedError("缺少有效的登录凭证")

    # Explicitly enforce isolation between MCP_API_KEY and App user JWTs.
    if settings.mcp_api_key and hmac.compare_digest(cleaned, settings.mcp_api_key):
        raise UnauthorizedError("无效的登录凭证")

    try:
        payload = jwt.decode(
            cleaned,
            settings.jwt_secret_key,
            algorithms=[_JWT_ALGORITHM],
            options={"require": ["sub", "exp", "type"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise UnauthorizedError("登录凭证已过期，请重新登录") from exc
    except jwt.InvalidTokenError as exc:
        raise UnauthorizedError("无效的登录凭证") from exc

    if payload.get("type") != expected_type:
        raise UnauthorizedError("登录凭证类型不匹配")

    raw_sub = payload.get("sub")
    if not isinstance(raw_sub, str) or not raw_sub.isdigit():
        raise UnauthorizedError("无效的登录凭证")

    return payload


def bootstrap_admin_if_empty(db: Session, settings: Settings) -> User | None:
    """Create the initial admin account when the users table is empty.

    Raises ValueError in prod if BOOTSTRAP_ADMIN_PASSWORD is empty or still the weak default.
    """
    existing_count = db.scalar(select(func.count()).select_from(User)) or 0
    if existing_count > 0:
        return None

    password = settings.bootstrap_admin_password
    if settings.app_env.lower() == "prod" and password in _WEAK_DEFAULT_ADMIN_PASSWORDS:
        raise ValueError("Refusing to bootstrap admin with weak default password in prod")

    username = settings.bootstrap_admin_username.strip()
    if not username or not password:
        raise ValueError("Bootstrap admin username and password must be non-empty")

    admin = User(
        username=username,
        password_hash=hash_password(password),
        role="admin",
        is_active=True,
    )
    db.add(admin)
    db.commit()
    db.refresh(admin)
    logger.info("Bootstrapped initial admin account: username=%s id=%d", admin.username, admin.id)
    return admin


class AuthService:
    """Application authentication workflows (login, refresh, password rotation)."""

    @staticmethod
    def authenticate(
        db: Session,
        settings: Settings,
        username: str,
        password: str,
    ) -> TokenResponse:
        """Verify username/password and return a fresh access + refresh token pair."""
        user = db.scalar(select(User).where(User.username == username))
        if user is None or not verify_password(password, user.password_hash):
            raise UnauthorizedError("用户名或密码错误")

        if not user.is_active:
            raise UnauthorizedError("账号已被禁用，请联系管理员")

        return TokenResponse(
            access_token=create_access_token(user, settings),
            refresh_token=create_refresh_token(user, settings),
            user=UserPublic.model_validate(user),
        )

    @staticmethod
    def refresh_access_token(
        db: Session,
        settings: Settings,
        refresh_token: str,
    ) -> AccessTokenResponse:
        """Validate a refresh JWT and issue a new access JWT for an active user."""
        payload = decode_token(refresh_token, settings, expected_type="refresh")
        user = db.get(User, int(payload["sub"]))
        if user is None or not user.is_active:
            raise UnauthorizedError("用户不存在或已被禁用")

        return AccessTokenResponse(
            access_token=create_access_token(user, settings),
        )

    @staticmethod
    def change_password(
        db: Session,
        user: User,
        old_password: str,
        new_password: str,
    ) -> None:
        """Verify the user's current password and persist the new Argon2id hash."""
        if not verify_password(old_password, user.password_hash):
            raise BadRequestError("原密码错误")

        user.password_hash = hash_password(new_password)
        db.add(user)
        db.commit()
