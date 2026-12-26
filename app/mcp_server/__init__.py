"""Read-only MCP server package (strictly exposes 6 read-only tools)."""

from app.mcp_server.auth import McpBearerAuthMiddleware
from app.mcp_server.server import ALLOWED_MCP_TOOL_NAMES, create_mcp_server

__all__ = [
    "ALLOWED_MCP_TOOL_NAMES",
    "McpBearerAuthMiddleware",
    "create_mcp_server",
]
