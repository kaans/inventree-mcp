"""Parameters and BOMs as a user who may neither create parameter templates nor delete anything."""

from __future__ import annotations

import json
from types import SimpleNamespace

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
    names = ["Capacitance", "Connectivity", "Power (Watts)"]
    db = SimpleNamespace(
        staff=False, may_delete=False, writes=[], bom={},
        parts={i: {"pk": i, "name": f"P{i}", "assembly": False} for i in (1, 2, 3, 4)},
        templates=[{"pk": i, "name": n, "units": "", "enabled": True} for i, n in enumerate(names, 1)],
        params={},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        path, query, method = request.url.path.removeprefix("/api/"), request.url.params, request.method
        body = json.loads(request.content) if request.content else None
        pk = int(path.rstrip("/").rsplit("/", 1)[-1]) if path.rstrip("/").rsplit("/", 1)[-1].isdigit() else None
        if method != "GET":
            db.writes.append((method, path, body))
        forbidden = httpx.Response(403, json={"detail": "no permission"})

        def page(rows):
            start = int(query.get("offset", 0))
            return httpx.Response(200, json={"count": len(rows), "results": rows[start:start + int(query["limit"])]})

        if path.startswith("parameter/template/"):
            if method == "GET":
                return page(db.templates)
            if not db.staff:
                return forbidden
            db.templates.append({"pk": len(db.templates) + 1, **body})
            return httpx.Response(201, json=db.templates[-1])
        if path.startswith("parameter/"):
            if method == "GET":
                by_pk = {t["pk"]: t for t in db.templates}
                return page([{**p, "template_detail": by_pk[p["template"]]} for p in db.params.values()
                             if p["model_id"] == int(query["model_id"])])
            if body["data"] == "bad":
                return httpx.Response(400, json={"data": ["Could not convert bad"]})
            pk = pk or len(db.params) + 1
            db.params[pk] = {**db.params.get(pk, {"pk": pk}), **body}
            return httpx.Response(200, json=db.params[pk])
        if path.startswith("bom/"):
            if method == "GET":
                return page([b for b in db.bom.values() if b["part"] == int(query["part"])])
            if method == "DELETE":
                if not db.may_delete:
                    return forbidden
                del db.bom[pk]
                return httpx.Response(204)
            if method == "POST" and not db.parts.get(body["sub_part"], {"component": False}).get("component", True):
                return httpx.Response(400, json={"sub_part": ["does not exist"]})
            pk = pk or len(db.bom) + 1
            db.bom[pk] = {**db.bom.get(pk, {"pk": pk}), **body}
            return httpx.Response(200, json=db.bom[pk])
        if path == "part/category/":
            return page([{"pk": 7, "name": "Kits", "pathstring": "A/Kits"}, {"pk": 8, "name": "Kits", "pathstring": "B/Kits"}])
        if path == "part/":
            assert query["category"] == "7"
            return page(list(db.parts.values()))
        if pk not in db.parts:
            return httpx.Response(404, json={"detail": "No Part"})
        db.parts[pk].update(body or {})
        return httpx.Response(200, json=db.parts[pk])

    s = Settings.from_env()
    monkeypatch.setattr(server, "_settings", s)
    monkeypatch.setattr(server, "_client", InvenTreeClient(s, httpx.MockTransport(handler)))
    return db


async def call(name, /, **args):
    return json.loads((await server.mcp.call_tool(name, args)).content[0].text)


async def test_a_missing_template_does_not_stop_the_other_values(inv):
    r = await call("set_part_parameters", part_id=1, parameters={
        "RAM": "1 GB", "Power(Watts)": "1", "Capacitance": "bad", "connectivity": "USB"})
    assert r["changed"] == ["connectivity"] and r["parameters"] == {"Connectivity": "USB"}
    assert "only staff users" in r["failed"]["RAM"]
    assert "Power (Watts)" in r["failed"]["Power(Watts)"]
    assert "Could not convert" in r["failed"]["Capacitance"]
    # Asked once, not again for every missing name.
    assert sum(path == "parameter/template/" for _, path, _ in inv.writes) == 1


async def test_staff_creates_the_missing_template_unless_told_not_to(inv):
    inv.staff = True
    r = await call("set_part_parameters", part_id=1, parameters={"RAM": "1 GB"}, create_missing_templates=False)
    assert "no such template" in r["failed"]["RAM"] and not inv.writes
    assert (await call("set_part_parameters", part_id=1, parameters={"RAM": "1 GB"}))["parameters"] == {"RAM": "1 GB"}


async def test_several_parts(inv):
    await call("set_part_parameters", part_id=2, parameters={"Capacitance": "1uF"})
    inv.writes.clear()
    r = await call("set_part_parameters", parts=[
        {"part_id": 1, "parameters": {"Capacitance": "1uF"}},
        {"part_id": 99, "parameters": {"Capacitance": "1uF"}},
        {"part_id": 2, "parameters": {"Capacitance": "1uF", "Connectivity": "x" * 600}},
    ])
    first, second, third = r["parts"]
    assert first["changed"] == ["Capacitance"] and "404" in second["error"]
    assert third["unchanged"] == ["Capacitance"] and third["shortened_to_500_characters"] == ["Connectivity"]
    assert r["parts_with_problems"] == [99]
    assert len(inv.writes) == 2


@pytest.mark.parametrize("args", [{}, {"part_id": 1}, {"parts": [{"part_id": 1}]},
    {"part_id": 1, "parameters": {"a": "b"}, "parts": [{"part_id": 1, "parameters": {"a": "b"}}]}])
async def test_unclear_requests_write_nothing(inv, args):
    with pytest.raises(ToolError):
        await call("set_part_parameters", **args)
    assert not inv.writes


async def test_list_shows_what_is_missing(inv):
    await call("set_part_parameters", part_id=1, parameters={"Capacitance": "1uF", "Connectivity": "USB"})
    r = await call("list_part_parameters", part_ids=[1, 2, 99], names=["capacitance"])
    assert r["parts"][0]["parameters"] == {"Capacitance": "1uF"} and r["parts"][0]["missing"] == []
    assert r["parts"][1]["missing"] == ["capacitance"] and "404" in r["parts"][2]["error"]
    r = await call("list_part_parameters", category="a/kits", names=["Capacitance", "Power(Watts)"], only_incomplete=True, limit=3)
    assert [p["part_id"] for p in r["parts"]] == [1, 2, 3] and r["next_offset"] == 3
    assert r["no_such_template_but_similar"] == {"Power(Watts)": ["Power (Watts)"]}
    for category, reason in (("Kits", "Several"), ("Nope", "not found")):
        with pytest.raises(ToolError, match=reason):
            await call("list_part_parameters", category=category)


async def test_templates(inv):
    assert [t["name"] for t in (await call("list_parameter_templates", search="power watts"))["templates"]] == ["Power (Watts)"]
    assert (await call("list_parameter_templates"))["count"] == 3
    assert (await call("create_parameter_template", name="capacitance"))["created"] is False
    with pytest.raises(ToolError, match="already Power"):
        await call("create_parameter_template", name="power(watts)")
    with pytest.raises(ToolError, match="only staff"):
        await call("create_parameter_template", name="RAM")
    inv.staff = True
    assert (await call("create_parameter_template", name="RAM", choices=["1", "2"]))["created"] is True


async def test_set_bom_names_a_part_that_is_no_component(inv):
    inv.parts[3]["component"] = False
    r = await call("set_bom", part_id=4, items=[{"part_id": 3}, {"part_id": 1, "reference": "IC1"}])
    assert "not marked as a component" in r["failed"]["3"] and r["added"] == [1]


async def test_set_bom(inv):
    r = await call("set_bom", part_id=4, items=[{"part_id": 1, "quantity": 2}, {"part_id": 99}, {"part_id": 2}])
    assert r["added"] == [1, 2] and "does not exist" in r["failed"]["99"] and inv.parts[4]["assembly"]
    r = await call("set_bom", part_id=4, items=[{"part_id": 1, "quantity": 3}, {"part_id": 2, "quantity": 1}])
    assert (r["updated"], r["unchanged"], r["bom_lines"]) == ([1], [2], 2)
    r = await call("set_bom", part_id=4, items=[{"part_id": 1}], remove_others=True)
    assert r["removed"] == [] and "not removed" in r["failed"]["2"] and r["bom_lines"] == 2
    inv.may_delete = True
    r = await call("set_bom", part_id=4, items=[{"part_id": 1}], remove_others=True)
    assert r["removed"] == [2] and [b["quantity"] for b in inv.bom.values()] == [3]
    for items in ([{"part_id": 1}, {"part_id": 1}], [{"quantity": 1}], []):
        with pytest.raises(ToolError):
            await call("set_bom", part_id=4, items=items, remove_others=True)
