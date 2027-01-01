"""Related parts: one relation for both parts, whichever way round it was stored."""

from __future__ import annotations

import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import server
from inventree_mcp.client import InvenTreeClient
from inventree_mcp.config import Settings


@pytest.fixture
def inv(monkeypatch, tmp_path):
    monkeypatch.setenv("INVENTREE_MCP_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("INVENTREE_URL", "http://inventree.test")
    monkeypatch.setenv("INVENTREE_TOKEN", "x")
    relations: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/")
        if request.method == "GET":
            part = int(request.url.params["part"])
            rows = [r for r in relations if part in (r["part_1"], r["part_2"])]
            return httpx.Response(200, json={"count": len(rows), "results": rows})
        body = json.loads(request.content)
        if request.method == "PATCH":
            row = relations[int(path.rstrip("/").rsplit("/", 1)[-1]) - 1]
            row.update(body)
            return httpx.Response(200, json=row)
        if body["part_2"] == 99:
            return httpx.Response(400, json={"part_2": ["object does not exist"]})
        detail = {f"{k}_detail": {"name": f"P{body[k]}"} for k in ("part_1", "part_2")}
        relations.append({"pk": len(relations) + 1, **body, **detail})
        return httpx.Response(201, json=relations[-1])

    s = Settings.from_env()
    monkeypatch.setattr(server, "_settings", s)
    monkeypatch.setattr(server, "_client", InvenTreeClient(s, httpx.MockTransport(handler)))
    return relations


async def relate(a, b, **args):
    r = await server.mcp.call_tool("add_related_part", {"part_id": a, "related_part_id": b, **args})
    return json.loads(r.content[0].text)


async def test_adds_once_in_either_direction(inv):
    r = await relate(1, 2, note="PCB of")
    assert r["status"] == "added" and r["related"] == {"part_id": 2, "part": "P2", "note": "PCB of"}
    r = await relate(2, 1)
    assert r["status"] == "unchanged" and r["related"] == {"part_id": 1, "part": "P1", "note": "PCB of"}
    assert (await relate(2, 1, note="new"))["status"] == "note updated"
    assert (await relate(1, 3))["status"] == "added"
    assert [(r["part_1"], r["part_2"], r["note"]) for r in inv] == [(1, 2, "new"), (1, 3, "")]


@pytest.mark.parametrize("other, args, reason", [(1, {}, "itself"), (99, {}, "does not exist"), (2, {"note": "x" * 501}, "500")])
async def test_says_why_it_failed(inv, other, args, reason):
    with pytest.raises(ToolError, match=reason):
        await relate(1, other, **args)
    assert not inv
