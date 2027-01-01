"""Where the client connects, and as which host."""

from __future__ import annotations

import httpx
import pytest

from inventree_mcp.client import InvenTreeClient
from inventree_mcp.config import Settings


@pytest.mark.parametrize("internal, url, host", [
    (None, "https://inventree.test/api/user/me/", "inventree.test"),
    ("http://inventree.ns.svc/", "http://inventree.ns.svc/api/user/me/", "inventree.test"),
])
async def test_internal_url(monkeypatch, tmp_path, internal, url, host):
    monkeypatch.setenv("INVENTREE_MCP_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("INVENTREE_URL", "https://inventree.test")
    monkeypatch.setenv("INVENTREE_TOKEN", "x")
    monkeypatch.delenv("INVENTREE_INTERNAL_URL", raising=False)
    if internal:
        monkeypatch.setenv("INVENTREE_INTERNAL_URL", internal)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    await InvenTreeClient(Settings.from_env(), httpx.MockTransport(handler)).get("user/me/")
    assert str(seen[0].url) == url
    assert seen[0].headers["host"] == host
