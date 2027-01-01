"""set_part_image from a picture or a web page, and what the model reads when a tool fails."""

from __future__ import annotations

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

from inventree_mcp import server
from inventree_mcp.client import InvenTreeClient, page_pictures
from inventree_mcp.config import Settings
from inventree_mcp.errors import explain

PAGES = {
    "/board": '<meta property="og:image" content="/img/logo.png"><img src="/img/board.png">',
    "/empty": "<p>none</p>",
}


@pytest.fixture
def uploads(monkeypatch, tmp_path) -> list[bytes]:
    monkeypatch.setenv("INVENTREE_MCP_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("INVENTREE_URL", "http://inventree.test")
    monkeypatch.setenv("INVENTREE_TOKEN", "x")
    sent: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "inventree.test":
            sent.append(request.read())
            return httpx.Response(200, json={"pk": 1, "image": "/media/part_images/board.png"})
        if path in PAGES:
            return httpx.Response(200, text=PAGES[path], headers={"content-type": "text/html; charset=utf-8"})
        if path == "/img/board.png":
            return httpx.Response(200, content=b"PNG-DATA", headers={"content-type": "image/png"})
        return httpx.Response(404)

    s = Settings.from_env()
    monkeypatch.setattr(server, "_settings", s)
    monkeypatch.setattr(server, "_client", InvenTreeClient(s, httpx.MockTransport(handler)))
    return sent


async def test_sets_the_picture(uploads):
    await server.mcp.call_tool("set_part_image", {"part_id": 1, "image_url": "https://shop.test/img/board.png"})
    assert len(uploads) == 1
    assert b"PNG-DATA" in uploads[0] and b'filename="board.png"' in uploads[0]


@pytest.mark.parametrize("path, reason", [("guess.png", "answered 404 Not Found"), ("empty", "names no pictures"),
    ("board", r"(?s)not a picture.*https://shop.test/img/logo.png\nhttps://shop.test/img/board.png")])
async def test_says_why_it_failed(uploads, path, reason):
    with pytest.raises(ToolError, match=reason) as e:
        await server.mcp.call_tool("set_part_image", {"part_id": 1, "image_url": f"https://shop.test/{path}"})
    assert not isinstance(e.value, UnexpectedToolError)
    assert not uploads


def test_page_pictures():
    html = (
        '<meta name="twitter:image" content="//cdn.test/o.png?a=1&amp;b=2"><img src="a.png"><img src="a.png">'
        '<img src="data:image/gif;base64,R0" data-src="lazy.jpg"><img src="/icon.svg"><img>'
    )
    assert page_pictures(html, "https://shop.test/x/") == [
        "https://cdn.test/o.png?a=1&b=2", "https://shop.test/x/a.png", "https://shop.test/x/lazy.jpg",
    ]


def test_no_keys_in_the_explanation():
    request = httpx.Request("POST", "https://api.test/search?apiKey=SECRET&x=1")
    text = explain(httpx.HTTPStatusError("", request=request, response=httpx.Response(403, request=request)))
    assert "SECRET" not in text and "403" in text and "x=1" in text
    assert explain(httpx.ConnectError("refused"))


async def test_a_bug_stays_in_the_log(monkeypatch):
    def broken():
        raise KeyError("internal detail")

    monkeypatch.setattr(server, "api", broken)
    with pytest.raises(UnexpectedToolError) as e:
        await server.mcp.call_tool("inventree_api", {"method": "GET", "path": "x"})
    assert "internal detail" not in str(e.value)
