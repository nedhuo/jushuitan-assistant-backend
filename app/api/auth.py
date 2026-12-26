"""Authentication REST endpoints (/api/v1/auth/*)."""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import get_app_settings, get_current_user
from app.config import Settings
from app.db.models import User
from app.db.session import get_db
from app.schemas.auth import (
    AccessTokenResponse,
    ChangePasswordRequest,
    LoginRequest,
    MessageResponse,
    RefreshTokenRequest,
    TokenResponse,
    UserPublic,
)
from app.services.auth_service import AuthService

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


@router.post("/login", response_model=TokenResponse)
def login(
    payload: LoginRequest,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> TokenResponse:
    """Authenticate with username and password to obtain JWT access & refresh tokens."""
    return AuthService.authenticate(db, settings, payload.username, payload.password)


@router.post("/refresh", response_model=AccessTokenResponse)
def refresh_token(
    payload: RefreshTokenRequest,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> AccessTokenResponse:
    """Exchange a valid refresh token for a new access token."""
    return AuthService.refresh_access_token(db, settings, payload.refresh_token)


@router.get("/me", response_model=UserPublic)
def get_me(
    current_user: Annotated[User, Depends(get_current_user)],
) -> UserPublic:
    """Return the currently authenticated user's profile and role."""
    return UserPublic.model_validate(current_user)


@router.post("/change-password", response_model=MessageResponse)
def change_password(
    payload: ChangePasswordRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> MessageResponse:
    """Change the currently authenticated user's password after verifying the old password."""
    AuthService.change_password(
        db,
        current_user,
        payload.old_password,
        payload.new_password,
    )
    return MessageResponse(message="密码修改成功")
