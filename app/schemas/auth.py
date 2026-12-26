"""Pydantic schemas for authentication, JWT tokens, and user profiles."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import AwareDatetime

RoleLiteral = Literal["viewer", "operator", "admin"]


class UserPublic(BaseModel):
    """Public user profile returned by login and /auth/me endpoints."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    role: RoleLiteral


class UserDetail(UserPublic):
    """Extended user record including account status and creation time for admin views."""

    is_active: bool = True
    created_at: AwareDatetime


class LoginRequest(BaseModel):
    """Username/password login credentials."""

    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1)


class TokenResponse(BaseModel):
    """JWT access + refresh token pair with authenticated user info."""

    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    user: UserPublic


class RefreshTokenRequest(BaseModel):
    """Request payload for exchanging a refresh token for a new access token."""

    refresh_token: str = Field(..., min_length=1)


class AccessTokenResponse(BaseModel):
    """Fresh JWT access token response."""

    access_token: str
    token_type: Literal["bearer"] = "bearer"


class ChangePasswordRequest(BaseModel):
    """Self-service password change request requiring verification of the current password."""

    old_password: str = Field(..., min_length=1)
    new_password: str = Field(..., min_length=8, max_length=128)


class MessageResponse(BaseModel):
    """Simple confirmation message envelope."""

    message: str
