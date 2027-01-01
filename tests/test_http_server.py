"""HTTP mode: the access token, the health check, and what is offered remotely."""

from __future__ import annotations

import httpx
import pytest
from mcp.server.mcpserver import MCPServer

from inventree_mcp import http_server

TOKEN = "t" * 40
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
LIST_TOOLS = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


@pytest.fixture
def mcp() -> MCPServer:
    server = MCPServer("test")

    @server.tool()
    def ping() -> str:
        return "pong"

    @server.tool()
    def upload_attachment(path: str) -> str:
        return path

    return server


@pytest.fixture(autouse=True)
def environment(monkeypatch, tmp_path):
    monkeypatch.delenv("INVENTREE_MCP_UPLOAD_DIRS", raising=False)
    monkeypatch.delenv("INVENTREE_MCP_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("INVENTREE_MCP_ENV_FILE", str(tmp_path / "none.env"))


async def request(mcp: MCPServer, method: str, path: str, **kwargs) -> httpx.Response:
    app = http_server.build_app(mcp, TOKEN, host="0.0.0.0")
    async with app.app.router.lifespan_context(app.app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mcp.test") as client:
            return await client.request(method, path, **kwargs)


async def tools(mcp: MCPServer, authorization: str = f"Bearer {TOKEN}") -> set[str]:
    r = await request(mcp, "POST", "/mcp", json=LIST_TOOLS, headers={**HEADERS, "Authorization": authorization})
    assert r.status_code == 200, r.text
    return {t["name"] for t in r.json()["result"]["tools"]}


@pytest.mark.parametrize("authorization", [
    None, "", "Bearer", "Bearer ", f"Bearer {TOKEN}x", f"Bearer {TOKEN[:-1]}", f"Basic {TOKEN}", TOKEN, "Bearer \xff",
])
async def test_refuses_without_the_token(mcp, authorization):
    headers = dict(HEADERS) if authorization is None else {**HEADERS, "Authorization": authorization.encode("latin-1")}
    r = await request(mcp, "POST", "/mcp", json=LIST_TOOLS, headers=headers)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"


async def test_refuses_two_authorization_headers(mcp):
    headers = [*HEADERS.items(), ("Authorization", f"Bearer {TOKEN}"), ("Authorization", "Bearer other")]
    assert (await request(mcp, "POST", "/mcp", json=LIST_TOOLS, headers=headers)).status_code == 401


async def test_token_in_the_url_does_not_count(mcp):
    r = await request(mcp, "POST", f"/mcp?token={TOKEN}", json=LIST_TOOLS, headers=HEADERS)
    assert r.status_code == 401


async def test_unknown_paths_need_the_token_too(mcp):
    assert (await request(mcp, "GET", "/")).status_code == 401


async def test_lists_tools_with_the_token(mcp):
    assert "ping" in await tools(mcp)
    assert "ping" in await tools(mcp, f"bearer {TOKEN}")


async def test_health_check_needs_no_token(mcp):
    r = await request(mcp, "GET", "/healthz")
    assert (r.status_code, r.json()) == (200, {"status": "ok"})


async def test_no_local_files_unless_folders_are_set(mcp, monkeypatch, tmp_path):
    monkeypatch.setenv("INVENTREE_MCP_UPLOAD_DIRS", str(tmp_path))
    assert "upload_attachment" in await tools(mcp)
    monkeypatch.delenv("INVENTREE_MCP_UPLOAD_DIRS")
    assert await tools(mcp) == {"ping"}


@pytest.mark.parametrize("token", [None, "", "short", " " * 40])
def test_does_not_start_without_a_long_token(monkeypatch, token):
    if token is not None:
        monkeypatch.setenv("INVENTREE_MCP_AUTH_TOKEN", token)
    with pytest.raises(SystemExit, match="INVENTREE_MCP_AUTH_TOKEN"):
        http_server.auth_token()


def test_reads_the_token_from_the_environment(monkeypatch):
    monkeypatch.setenv("INVENTREE_MCP_AUTH_TOKEN", TOKEN)
    assert http_server.auth_token() == TOKEN
