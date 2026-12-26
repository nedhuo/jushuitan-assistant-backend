"""Jushuitan OAuth token persistence and concurrency-safe auto-refresh manager."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db.models import JstTokenState, utc_now
from app.db.session import session_scope
from app.errors import JstApiError
from app.jushuitan.signer import sign_params

logger = logging.getLogger(__name__)

REFRESH_TOKEN_PATH = "/openWeb/auth/refreshToken"
FORM_CONTENT_TYPE = "application/x-www-form-urlencoded;charset=UTF-8"
DEFAULT_TOKEN_TTL_DAYS = 30
DEFAULT_REFRESH_THRESHOLD_DAYS = 3


def _normalize_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _redact_text(text: str, secrets: tuple[str, ...]) -> str:
    redacted = text
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


@dataclass(frozen=True, slots=True)
class TokenInfo:
    """Snapshot of persisted Jushuitan OAuth token state."""

    access_token: str
    refresh_token: str
    expires_at: datetime
    updated_at: datetime

    @property
    def remaining_days(self) -> int:
        """Whole non-negative days remaining until expiration."""
        delta = _normalize_utc(self.expires_at) - utc_now()
        return max(0, delta.days)


def _row_to_token_info(row: JstTokenState) -> TokenInfo:
    return TokenInfo(
        access_token=row.access_token,
        refresh_token=row.refresh_token,
        expires_at=_normalize_utc(row.expires_at),
        updated_at=_normalize_utc(row.updated_at),
    )


def _is_expiring(info: TokenInfo, *, threshold_days: int) -> bool:
    return (_normalize_utc(info.expires_at) - utc_now()) < timedelta(days=threshold_days)


def _parse_expires_in(raw_value: Any, *, default_seconds: int) -> int:
    if raw_value is None or isinstance(raw_value, bool):
        return default_seconds
    try:
        seconds = int(raw_value)
    except (TypeError, ValueError):
        return default_seconds
    return seconds if seconds > 0 else default_seconds


class JstTokenManager:
    """Manages Jushuitan access/refresh tokens in DB with serialized refresh locking."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
        *,
        timeout: float = 15.0,
        default_ttl_days: int = DEFAULT_TOKEN_TTL_DAYS,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._http_client = http_client
        self._owns_http_client = http_client is None
        self._timeout = timeout
        self._default_ttl_days = default_ttl_days
        self._refresh_lock = asyncio.Lock()

    async def aclose(self) -> None:
        """Close the internally owned HTTP client if one was created."""
        if self._owns_http_client and self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=self._timeout)
        return self._http_client

    def bootstrap_from_settings(self) -> TokenInfo | None:
        """Seed jst_token_state (id=1) from settings if empty and jst_access_token is set."""
        with session_scope(self._session_factory) as session:
            existing = session.get(JstTokenState, 1)
            if existing is not None:
                return _row_to_token_info(existing)

            access_token = self._settings.jst_access_token.strip()
            if not access_token:
                return None

            now = utc_now()
            row = JstTokenState(
                id=1,
                access_token=access_token,
                refresh_token=self._settings.jst_refresh_token.strip(),
                expires_at=now + timedelta(days=self._default_ttl_days),
                updated_at=now,
            )
            session.add(row)
            session.flush()
            logger.info(
                "Bootstrapped Jushuitan token state from settings; expires_at=%s",
                row.expires_at.isoformat(),
            )
            return _row_to_token_info(row)

    def get_token_info(self) -> TokenInfo | None:
        """Read singleton token state from DB, bootstrapping from settings when empty."""
        with session_scope(self._session_factory) as session:
            row = session.get(JstTokenState, 1)
            if row is not None:
                return _row_to_token_info(row)
        return self.bootstrap_from_settings()

    async def get_access_token(self) -> str:
        """Return a valid access token, refreshing automatically when nearing expiry."""
        info = self.get_token_info()
        if info is None or not info.access_token:
            raise JstApiError(
                message="聚水潭访问令牌未配置",
                detail={"reason": "token_not_configured"},
            )

        if _is_expiring(info, threshold_days=DEFAULT_REFRESH_THRESHOLD_DAYS) and info.refresh_token:
            info = await self.refresh_token(force=False)

        return info.access_token

    async def refresh_if_needed(
        self,
        threshold_days: int = DEFAULT_REFRESH_THRESHOLD_DAYS,
    ) -> TokenInfo | None:
        """Refresh token if it expires within threshold_days; used by daily scheduler job."""
        info = self.get_token_info()
        if info is None:
            return None
        if not _is_expiring(info, threshold_days=threshold_days):
            return None
        if not info.refresh_token:
            logger.warning(
                "Jushuitan token expires within %d days but refresh_token is empty",
                threshold_days,
            )
            return None
        return await self.refresh_token(force=False, threshold_days=threshold_days)

    async def refresh_token(
        self,
        force: bool = False,
        *,
        threshold_days: int = DEFAULT_REFRESH_THRESHOLD_DAYS,
    ) -> TokenInfo:
        """Refresh access/refresh token upstream under lock and atomically update DB row id=1."""
        async with self._refresh_lock:
            current = self.get_token_info()
            if current is None or not current.refresh_token:
                raise JstApiError(
                    message="缺少可用的聚水潭 refresh_token，无法刷新令牌",
                    detail={"reason": "missing_refresh_token"},
                )

            if not force and not _is_expiring(current, threshold_days=threshold_days):
                return current

            if not self._settings.jst_app_key or not self._settings.jst_app_secret:
                raise JstApiError(
                    message="聚水潭 app_key 或 app_secret 未配置",
                    detail={"reason": "missing_app_credentials"},
                )

            refreshed = await self._call_refresh_endpoint(current)
            self._persist_token(refreshed)
            logger.info(
                "Jushuitan token refreshed successfully; expires_at=%s",
                refreshed.expires_at.isoformat(),
            )
            return refreshed

    async def _call_refresh_endpoint(self, current: TokenInfo) -> TokenInfo:
        params: dict[str, str] = {
            "app_key": self._settings.jst_app_key,
            "timestamp": str(int(time.time())),
            "charset": "utf-8",
            "grant_type": "refresh_token",
            "refresh_token": current.refresh_token,
            "scope": "all",
        }
        sign = sign_params(params, self._settings.jst_app_secret)
        params["sign"] = sign

        secrets = (
            self._settings.jst_app_secret,
            current.access_token,
            current.refresh_token,
            sign,
        )
        url = f"{self._settings.jst_base_url.rstrip('/')}{REFRESH_TOKEN_PATH}"

        try:
            response = await self._get_http_client().post(
                url,
                data=params,
                headers={"Content-Type": FORM_CONTENT_TYPE},
            )
        except httpx.HTTPError as exc:
            logger.error(
                "Jushuitan token refresh transport error: path=%s error_type=%s",
                REFRESH_TOKEN_PATH,
                type(exc).__name__,
            )
            raise JstApiError(
                message="刷新聚水潭访问令牌网络异常",
                detail={"path": REFRESH_TOKEN_PATH, "error_type": type(exc).__name__},
            ) from exc

        if response.status_code >= 400:
            logger.error(
                "Jushuitan token refresh HTTP error: path=%s status=%d",
                REFRESH_TOKEN_PATH,
                response.status_code,
            )
            raise JstApiError(
                message=f"刷新聚水潭访问令牌失败（HTTP {response.status_code}）",
                detail={"path": REFRESH_TOKEN_PATH, "http_status": response.status_code},
            )

        try:
            payload = response.json()
        except ValueError as exc:
            logger.error(
                "Jushuitan token refresh returned invalid JSON: path=%s",
                REFRESH_TOKEN_PATH,
            )
            raise JstApiError(
                message="聚水潭刷新令牌响应不是合法 JSON",
                detail={"path": REFRESH_TOKEN_PATH},
            ) from exc

        if not isinstance(payload, dict):
            raise JstApiError(
                message="聚水潭刷新令牌响应格式异常",
                detail={"path": REFRESH_TOKEN_PATH},
            )

        code = payload.get("code")
        if code not in (0, "0"):
            raw_msg = str(payload.get("msg") or "刷新聚水潭访问令牌失败")
            logger.error(
                "Jushuitan token refresh business error: path=%s jst_code=%s msg=%s",
                REFRESH_TOKEN_PATH,
                code,
                _redact_text(raw_msg, secrets),
            )
            raise JstApiError(
                message=raw_msg,
                detail={"jst_code": code, "path": REFRESH_TOKEN_PATH},
            )

        data = payload.get("data")
        if not isinstance(data, dict):
            raise JstApiError(
                message="聚水潭刷新令牌响应缺少 data 字段",
                detail={"path": REFRESH_TOKEN_PATH},
            )

        new_access_token = str(data.get("access_token") or "").strip()
        if not new_access_token:
            raise JstApiError(
                message="聚水潭刷新令牌响应缺少 access_token",
                detail={"path": REFRESH_TOKEN_PATH},
            )

        new_refresh_token = str(data.get("refresh_token") or "").strip() or current.refresh_token
        expires_in_seconds = _parse_expires_in(
            data.get("expires_in"),
            default_seconds=self._default_ttl_days * 86400,
        )
        now = utc_now()
        return TokenInfo(
            access_token=new_access_token,
            refresh_token=new_refresh_token,
            expires_at=now + timedelta(seconds=expires_in_seconds),
            updated_at=now,
        )

    def _persist_token(self, info: TokenInfo) -> None:
        with session_scope(self._session_factory) as session:
            row = session.get(JstTokenState, 1)
            if row is None:
                row = JstTokenState(
                    id=1,
                    access_token=info.access_token,
                    refresh_token=info.refresh_token,
                    expires_at=info.expires_at,
                    updated_at=info.updated_at,
                )
                session.add(row)
                return

            row.access_token = info.access_token
            row.refresh_token = info.refresh_token
            row.expires_at = info.expires_at
            row.updated_at = info.updated_at
