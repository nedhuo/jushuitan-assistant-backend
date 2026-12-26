"""Async HTTP client for Jushuitan Open API v2 with signing, rate limiting, and retry guard."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Mapping
from typing import Any

import httpx

from app.config import Settings
from app.errors import JstApiError, JstRateLimitedError
from app.jushuitan.rate_limiter import AsyncTokenBucket
from app.jushuitan.signer import sign_params
from app.jushuitan.token_manager import FORM_CONTENT_TYPE, JstTokenManager

logger = logging.getLogger(__name__)

_RATE_LIMIT_CODES: frozenset[Any] = frozenset({100, 101, 429, "100", "101", "429"})
_RATE_LIMIT_KEYWORDS: tuple[str, ...] = ("限流", "频率", "qps")


def _is_rate_limit_error(code: Any, msg: str) -> bool:
    if code in _RATE_LIMIT_CODES:
        return True
    lowered = msg.lower()
    return any(keyword in lowered for keyword in _RATE_LIMIT_KEYWORDS)


def _redact_text(text: str, secrets: tuple[str, ...]) -> str:
    redacted = text
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


class JushuitanClient:
    """Async Jushuitan Open Platform client enforcing signing, QPS limits, and safe retries."""

    def __init__(
        self,
        settings: Settings,
        token_manager: JstTokenManager,
        rate_limiter: AsyncTokenBucket | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = 15.0,
        *,
        backoff_base: float = 0.2,
    ) -> None:
        self._settings = settings
        self._token_manager = token_manager
        self._rate_limiter = rate_limiter or AsyncTokenBucket(
            rate_per_second=settings.jst_rate_limit_qps,
        )
        self._http_client = http_client
        self._owns_http_client = http_client is None
        self._timeout = timeout
        self._backoff_base = backoff_base

    async def __aenter__(self) -> JushuitanClient:
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the internally owned httpx.AsyncClient if created by this client."""
        if self._owns_http_client and self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=self._timeout)
        return self._http_client

    async def post(
        self,
        path: str,
        biz: Mapping[str, Any] | list[Any],
        *,
        retryable: bool = True,
        max_retries: int = 2,
    ) -> dict[str, Any]:
        """Execute a signed POST request against Jushuitan Open Platform.

        When ``retryable=False`` (mandatory for all write endpoints), transient network,
        HTTP 5xx, and rate-limit failures raise immediately with zero retries.
        """
        if not self._settings.jst_app_key or not self._settings.jst_app_secret:
            raise JstApiError(
                message="聚水潭 app_key 或 app_secret 未配置",
                detail={"path": path, "reason": "missing_app_credentials"},
            )

        normalized_path = f"/{path.lstrip('/')}"
        url = f"{self._settings.jst_base_url.rstrip('/')}{normalized_path}"
        biz_json = json.dumps(biz, ensure_ascii=False, separators=(",", ":"))
        attempts = (max(0, max_retries) + 1) if retryable else 1

        for attempt in range(attempts):
            can_retry = attempt < attempts - 1
            access_token = await self._token_manager.get_access_token()
            params = self._build_signed_params(access_token=access_token, biz_json=biz_json)
            secrets = self._collect_secrets(access_token=access_token, sign=params["sign"])

            await self._rate_limiter.acquire()

            response = await self._send_once(
                url=url,
                path=normalized_path,
                params=params,
                attempt=attempt,
                retryable=retryable,
                can_retry=can_retry,
            )
            if response is None:
                await self._sleep_backoff(attempt)
                continue

            outcome = self._handle_response(
                response=response,
                path=normalized_path,
                attempt=attempt,
                retryable=retryable,
                can_retry=can_retry,
                secrets=secrets,
            )
            if outcome is not None:
                return outcome

            await self._sleep_backoff(attempt)

        raise JstApiError(
            message="聚水潭接口调用失败",
            detail={"path": normalized_path},
        )

    def _build_signed_params(self, *, access_token: str, biz_json: str) -> dict[str, str]:
        params: dict[str, str] = {
            "app_key": self._settings.jst_app_key,
            "access_token": access_token,
            "timestamp": str(int(time.time())),
            "version": "2",
            "charset": "utf-8",
            "biz": biz_json,
        }
        params["sign"] = sign_params(params, self._settings.jst_app_secret)
        return params

    def _collect_secrets(self, *, access_token: str, sign: str) -> tuple[str, ...]:
        token_info = self._token_manager.get_token_info()
        refresh_token = token_info.refresh_token if token_info is not None else ""
        return (
            self._settings.jst_app_secret,
            self._settings.jst_access_token,
            self._settings.jst_refresh_token,
            access_token,
            refresh_token,
            sign,
        )

    async def _send_once(
        self,
        *,
        url: str,
        path: str,
        params: dict[str, str],
        attempt: int,
        retryable: bool,
        can_retry: bool,
    ) -> httpx.Response | None:
        try:
            return await self._get_http_client().post(
                url,
                data=params,
                headers={"Content-Type": FORM_CONTENT_TYPE},
            )
        except httpx.TimeoutException as exc:
            logger.warning(
                "Jushuitan request timed out: path=%s attempt=%d retryable=%s error_type=%s",
                path,
                attempt + 1,
                retryable,
                type(exc).__name__,
            )
            if can_retry:
                return None
            raise JstApiError(
                message="聚水潭接口请求超时",
                detail={"path": path, "error_type": type(exc).__name__},
            ) from exc
        except httpx.TransportError as exc:
            logger.warning(
                "Jushuitan transport error: path=%s attempt=%d retryable=%s error_type=%s",
                path,
                attempt + 1,
                retryable,
                type(exc).__name__,
            )
            if can_retry:
                return None
            raise JstApiError(
                message="聚水潭接口网络通信异常",
                detail={"path": path, "error_type": type(exc).__name__},
            ) from exc

    def _handle_response(
        self,
        *,
        response: httpx.Response,
        path: str,
        attempt: int,
        retryable: bool,
        can_retry: bool,
        secrets: tuple[str, ...],
    ) -> dict[str, Any] | None:
        if response.status_code == 429:
            logger.warning(
                "Jushuitan HTTP 429 rate limited: path=%s attempt=%d retryable=%s",
                path,
                attempt + 1,
                retryable,
            )
            if can_retry:
                return None
            raise JstRateLimitedError(
                message="触发聚水潭限流保护，请稍后重试",
                detail={"path": path, "http_status": 429},
            )

        if response.status_code >= 500:
            logger.warning(
                "Jushuitan HTTP %d upstream error: path=%s attempt=%d retryable=%s",
                response.status_code,
                path,
                attempt + 1,
                retryable,
            )
            if can_retry:
                return None
            raise JstApiError(
                message=f"聚水潭服务暂时不可用（HTTP {response.status_code}）",
                detail={"path": path, "http_status": response.status_code},
            )

        if response.status_code >= 400:
            logger.error(
                "Jushuitan HTTP %d client error: path=%s",
                response.status_code,
                path,
            )
            raise JstApiError(
                message=f"聚水潭接口返回 HTTP {response.status_code}",
                detail={"path": path, "http_status": response.status_code},
            )

        try:
            payload = response.json()
        except ValueError as exc:
            logger.error("Jushuitan returned invalid JSON: path=%s", path)
            raise JstApiError(
                message="聚水潭接口返回了非法的 JSON 响应",
                detail={"path": path},
            ) from exc

        if not isinstance(payload, dict):
            logger.error("Jushuitan returned non-object JSON payload: path=%s", path)
            raise JstApiError(
                message="聚水潭接口响应格式异常",
                detail={"path": path},
            )

        code = payload.get("code")
        if code in (0, "0"):
            data = payload.get("data")
            if isinstance(data, dict):
                return data
            return {"data": data}

        raw_msg = str(payload.get("msg") or "")
        safe_msg = _redact_text(raw_msg, secrets)
        if _is_rate_limit_error(code, raw_msg):
            logger.warning(
                "Jushuitan business rate limit: path=%s jst_code=%s attempt=%d retryable=%s msg=%s",
                path,
                code,
                attempt + 1,
                retryable,
                safe_msg,
            )
            if can_retry:
                return None
            raise JstRateLimitedError(
                message=raw_msg or "触发聚水潭限流保护，请稍后重试",
                detail={"jst_code": code, "path": path},
            )

        logger.error(
            "Jushuitan business error: path=%s jst_code=%s msg=%s",
            path,
            code,
            safe_msg,
        )
        raise JstApiError(
            message=raw_msg or "聚水潭接口返回错误",
            detail={"jst_code": code, "path": path},
        )

    async def _sleep_backoff(self, attempt: int) -> None:
        delay = self._backoff_base * (2**attempt)
        if delay > 0:
            await asyncio.sleep(delay)
