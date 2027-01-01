"""Tells the model why a tool failed.

The MCP SDK passes on only the text of a ToolError; for anything else the model reads "Error executing
tool x" and cannot correct itself.
"""

from __future__ import annotations

import re
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

from .client import InvenTreeError
from .distributors import DistributorError

# Failures whose text is meant for the caller. Anything else is a bug and stays in the log.
EXPECTED = (ValueError, InvenTreeError, DistributorError, httpx.HTTPError, httpx.InvalidURL)
_SECRET = re.compile(r"(?i)\b((?:api_?key|token|secret|password)=)[^&\s'\"]+")


def explain(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        text = f"{exc.request.method} {exc.request.url} answered {exc.response.status_code} {exc.response.reason_phrase}"
    elif isinstance(exc, httpx.RequestError):
        text = f"{type(exc).__name__}: {exc}"
        if exc._request is not None:
            text += f" ({exc.request.url})"
    else:
        text = str(exc) or type(exc).__name__
    return _SECRET.sub(r"\1***", text)


class ExplainingMCPServer(MCPServer):
    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError as exc:
            if isinstance(exc.__cause__, EXPECTED):
                raise ToolError(f"Error executing tool {name}: {explain(exc.__cause__)}") from exc.__cause__
            raise
