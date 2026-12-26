"""ASGI Bearer API key authentication middleware for the read-only /mcp server."""

from __future__ import annotations

import hmac
import json
from collections.abc import Callable
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send


class McpBearerAuthMiddleware:
    """Enforce `Authorization: Bearer <MCP_API_KEY>` on all HTTP requests to /mcp.

    Completely isolated from App user JWT authentication (AGENTS.md Rule #2).
    Uses constant-time `hmac.compare_digest` comparison.
    """

    def __init__(self, app: ASGIApp, api_key_provider: Callable[[], str]) -> None:
        self._app = app
        self._api_key_provider = api_key_provider

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        expected_key = (self._api_key_provider() or "").strip()
        if not expected_key:
            await _send_unauthorized(send, "MCP_API_KEY 未配置")
            return

        auth_header = _get_header(scope, b"authorization")
        if not auth_header or not auth_header.startswith("Bearer "):
            await _send_unauthorized(send, "缺少有效的 MCP Bearer API Key")
            return

        provided_key = auth_header[len("Bearer ") :].strip()
        if not provided_key or not hmac.compare_digest(provided_key, expected_key):
            await _send_unauthorized(send, "MCP API Key 无效")
            return

        await self._app(scope, receive, send)


def _get_header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return value.decode("latin-1")
    return None


async def _send_unauthorized(send: Send, message: str) -> None:
    payload: dict[str, Any] = {
        "code": "UNAUTHORIZED",
        "message": message,
        "detail": None,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"www-authenticate", b"Bearer"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})
