"""HTTP mode: the MCP server for clients that cannot start it themselves (claude.ai, the phone apps)."""

from __future__ import annotations

import hmac
import logging
import os
from typing import Any, Awaitable, Callable

import uvicorn
from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import upload_links
from .config import load_env_file

MCP_PATH = "/mcp"
HEALTH_PATH = "/healthz"
MIN_TOKEN_LENGTH = 32

Scope = dict[str, Any]
ASGIApp = Callable[[Scope, Callable[[], Awaitable[Any]], Callable[[Any], Awaitable[None]]], Awaitable[None]]


class RequireBearerToken:
    """Refuses every request without the access token, except the health check and the upload links,
    whose random address is their key."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan" or (scope["type"] == "http" and _is_open(scope["path"])):
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            return  # no websockets here
        given = [v for k, v in scope["headers"] if k == b"authorization"]
        if len(given) == 1 and hmac.compare_digest(_normalized(given[0]), self._expected):
            await self.app(scope, receive, send)
            return
        response = JSONResponse({"error": "unauthorized"}, 401, headers={"WWW-Authenticate": "Bearer"})
        await response(scope, receive, send)


def _is_open(path: str) -> bool:
    return path == HEALTH_PATH or path.startswith(upload_links.PREFIX)


def _normalized(value: bytes) -> bytes:
    """The scheme is case-insensitive (RFC 9110), the token is not."""
    scheme, _, token = value.partition(b" ")
    return b"Bearer " + token.strip() if scheme.lower() == b"bearer" else value


class _AccessLog(logging.Filter):
    """Leaves out health checks, and upload links because their address is a key."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return HEALTH_PATH not in message and upload_links.PREFIX not in message


def auth_token() -> str:
    load_env_file()
    token = os.environ.get("INVENTREE_MCP_AUTH_TOKEN", "").strip()
    if len(token) < MIN_TOKEN_LENGTH:
        raise SystemExit(
            f"HTTP mode needs INVENTREE_MCP_AUTH_TOKEN with at least {MIN_TOKEN_LENGTH} characters: whoever can "
            "reach the server could change the inventory otherwise. Create one with: openssl rand -hex 32"
        )
    return token


def build_app(mcp: MCPServer, token: str, host: str = "127.0.0.1", api: Callable[[], Any] | None = None) -> ASGIApp:
    # Without an explicit choice, the folder the server happens to run in would be readable remotely.
    if not os.environ.get("INVENTREE_MCP_UPLOAD_DIRS"):
        if any(t.name == "upload_attachment" for t in mcp._tool_manager.list_tools()):
            mcp.remove_tool("upload_attachment")

    # Stateless: every request stands alone, so a restart breaks no open conversation.
    app = mcp.streamable_http_app(streamable_http_path=MCP_PATH, stateless_http=True, json_response=True, host=host)

    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    app.add_route(HEALTH_PATH, health, methods=["GET"])
    public_url = os.environ.get("INVENTREE_MCP_PUBLIC_URL")
    if public_url and api:
        upload_links.install(app, mcp, api, public_url)
    return RequireBearerToken(app, token)


def run_http(mcp: MCPServer, host: str, port: int, api: Callable[[], Any]) -> None:
    app = build_app(mcp, auth_token(), host, api)
    logging.getLogger("uvicorn.access").addFilter(_AccessLog())
    log = logging.getLogger("inventree_mcp")
    log.setLevel(logging.INFO)
    if not logging.getLogger().handlers:
        log.addHandler(logging.StreamHandler())
    uvicorn.run(app, host=host, port=port, log_level="info", server_header=False)
