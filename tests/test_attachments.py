"""upload_attachment, list_attachments and add_attachment against a mocked InvenTree."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from inventree_mcp import server
from inventree_mcp.client import InvenTreeClient
from inventree_mcp.config import Settings
from inventree_mcp.uploads import UploadRefused

BASE = "http://inventree.test"


class FakeInvenTree:
    """Just enough of InvenTree's attachment API, plus one downloadable file."""

    def __init__(self) -> None:
        self.attachments: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str]] = []
        self.posts: list[httpx.Request] = []
        self.next_pk = 100

    def add(self, filename: str | None, model_type: str = "part", model_id: int = 12, **extra: Any) -> dict:
        a = {
            "pk": self.next_pk,
            "model_type": model_type,
            "model_id": model_id,
            "filename": filename,
            "attachment": f"/media/attachments/{model_type}/{model_id}/{filename}" if filename else None,
            "link": None,
            "comment": "",
            "file_size": 10 if filename else 0,
            "upload_date": "2026-12-18",
            **extra,
        }
        self.next_pk += 1
        self.attachments.append(a)
        return a

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        self.calls.append((request.method, url.path))
        if url.host == "files.example.com":
            return httpx.Response(200, content=b"%PDF-1.4", headers={"content-type": "application/pdf"})
        if url.path == "/api/attachment/" and request.method == "GET":
            q = url.params
            rows = [
                a for a in self.attachments
                if a["model_type"] == q.get("model_type") and str(a["model_id"]) == q.get("model_id")
            ]
            off, lim = int(q.get("offset", 0)), int(q.get("limit", 50))
            return httpx.Response(200, json={"count": len(rows), "results": rows[off:off + lim]})
        if url.path == "/api/attachment/" and request.method == "POST":
            request.read()
            self.posts.append(request)
            body = request.content
            filename = re.search(rb'name="attachment"; filename="([^"]+)"', body).group(1).decode()
            existing = {a["filename"] for a in self.attachments}
            if filename in existing:  # what Django's storage does on a clash
                stem, dot, ext = filename.partition(".")
                filename = f"{stem}_AbCdEf1{dot}{ext}"
            a = self.add(filename, _part(body, "model_type"), int(_part(body, "model_id")), comment=_part(body, "comment"))
            return httpx.Response(201, json=a)
        m = re.fullmatch(r"/api/attachment/(\d+)/", url.path)
        if m and request.method == "DELETE":
            self.attachments = [a for a in self.attachments if a["pk"] != int(m.group(1))]
            return httpx.Response(204)
        return httpx.Response(404, json={"detail": f"not mocked: {request.method} {url}"})


@pytest.fixture
def work(tmp_path: Path) -> Path:
    (tmp_path / "footprints").mkdir()
    (tmp_path / "footprints" / "R_0603.kicad_mod").write_text("(module R_0603)")
    (tmp_path / "R_0603.step").write_bytes(b"ISO-10303-21;")
    return tmp_path


@pytest.fixture
async def fake(work: Path, monkeypatch: pytest.MonkeyPatch):
    inv = FakeInvenTree()
    settings = Settings(
        inventree_url=BASE, inventree_token="t", inventree_username=None, inventree_password=None,
        verify_ssl=True, mouser_api_key=None, digikey_client_id=None, digikey_client_secret=None,
        digikey_site="DE", digikey_language="en", digikey_currency="EUR",
        lcsc_enabled=False, pollin_enabled=False, upload_dirs=(work,), upload_max_mb=1,
    )
    client = InvenTreeClient(settings, transport=httpx.MockTransport(inv.handler))
    monkeypatch.setattr(server, "_settings", settings)
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.chdir(work)
    yield inv
    await client.aclose()


def _part(body: bytes, name: str) -> str:
    return re.search(rb'name="%s"\r\n\r\n([^\r]*)\r\n' % name.encode(), body).group(1).decode()


async def test_upload_sends_multipart_with_name_and_type(fake: FakeInvenTree):
    result = await server.upload_attachment("part", 12, "footprints/R_0603.kicad_mod", comment="Footprint")

    assert len(fake.posts) == 1
    body = fake.posts[0].content
    assert _part(body, "model_type") == "part"
    assert _part(body, "model_id") == "12"
    assert _part(body, "comment") == "Footprint"
    assert b'name="attachment"; filename="R_0603.kicad_mod"\r\nContent-Type: text/plain\r\n\r\n(module R_0603)' in body
    assert result == {
        "attachment_id": 100,
        "file": f"{BASE}/media/attachments/part/12/R_0603.kicad_mod",
        "name": "R_0603.kicad_mod",
        "size": 10,
        "replaced": False,
    }


async def test_upload_step_with_custom_name(fake: FakeInvenTree):
    result = await server.upload_attachment("supplierpart", 3, str(Path.cwd() / "R_0603.step"), name="model.stp")
    assert b'filename="model.stp"\r\nContent-Type: model/step' in fake.posts[0].content
    assert result["name"] == "model.stp"


async def test_existing_file_is_returned_and_nothing_posted(fake: FakeInvenTree):
    old = fake.add("R_0603.kicad_mod")
    result = await server.upload_attachment("part", 12, "footprints/R_0603.kicad_mod")
    assert fake.posts == []
    assert result["attachment_id"] == old["pk"]
    assert result["note"] == "already attached"
    assert result["replaced"] is False


async def test_second_upload_adds_nothing(fake: FakeInvenTree):
    await server.upload_attachment("part", 12, "footprints/R_0603.kicad_mod")
    again = await server.upload_attachment("part", 12, "footprints/R_0603.kicad_mod")
    assert len(fake.posts) == 1
    assert again["note"] == "already attached"


async def test_file_renamed_on_clash_still_counts_as_attached(fake: FakeInvenTree):
    fake.add("R_0603_XyZ1234.kicad_mod")
    result = await server.upload_attachment("part", 12, "footprints/R_0603.kicad_mod")
    assert fake.posts == []
    assert result["name"] == "R_0603_XyZ1234.kicad_mod"


async def test_same_name_on_another_object_does_not_count(fake: FakeInvenTree):
    fake.add("R_0603.kicad_mod", model_id=13)
    fake.add("R_0603.kicad_mod", model_type="company", model_id=12)
    await server.upload_attachment("part", 12, "footprints/R_0603.kicad_mod")
    assert len(fake.posts) == 1


async def test_replace_deletes_then_posts(fake: FakeInvenTree):
    old = fake.add("R_0603.kicad_mod")
    dup = fake.add("R_0603_AbCdEf9.kicad_mod")
    result = await server.upload_attachment("part", 12, "footprints/R_0603.kicad_mod", replace=True)
    deletes = [c for c in fake.calls if c[0] == "DELETE"]
    assert deletes == [("DELETE", f"/api/attachment/{old['pk']}/"), ("DELETE", f"/api/attachment/{dup['pk']}/")]
    assert fake.calls.index(deletes[-1]) < fake.calls.index(("POST", "/api/attachment/"))
    assert result["replaced"] is True
    assert result["name"] == "R_0603.kicad_mod"
    assert [a["filename"] for a in fake.attachments] == ["R_0603.kicad_mod"]


async def test_refused_path_makes_no_request(fake: FakeInvenTree, work: Path):
    (work / ".env").write_text("INVENTREE_TOKEN=x")
    outside = work.parent / f"{work.name}-outside.txt"
    outside.write_text("not for upload")
    with pytest.raises(UploadRefused, match="dot"):
        await server.upload_attachment("part", 12, ".env")
    with pytest.raises(UploadRefused, match="outside"):
        await server.upload_attachment("part", 12, str(outside))
    assert fake.calls == []


async def test_file_over_limit_is_refused(fake: FakeInvenTree, work: Path):
    (work / "huge.step").write_bytes(b"x" * 1_000_001)
    with pytest.raises(UploadRefused, match="over the limit"):
        await server.upload_attachment("part", 12, "huge.step")
    assert fake.calls == []


async def test_list_attachments(fake: FakeInvenTree):
    fake.add("R_0603.kicad_mod", comment="Footprint")
    fake.add(None, link="https://example.com/ds.pdf", comment="Datasheet")
    assert await server.list_attachments("part", 12) == [
        {
            "attachment_id": 100, "name": "R_0603.kicad_mod",
            "link": f"{BASE}/media/attachments/part/12/R_0603.kicad_mod",
            "comment": "Footprint", "size": 10, "uploaded": "2026-12-18",
        },
        {
            "attachment_id": 101, "name": None, "link": "https://example.com/ds.pdf",
            "comment": "Datasheet", "size": None, "uploaded": "2026-12-18",
        },
    ]


async def test_add_attachment_download_uses_shared_helper(fake: FakeInvenTree):
    url = "https://files.example.com/docs/ds.pdf"
    first = await server.add_attachment("part", 12, url, comment="Datasheet", download=True)
    body = fake.posts[0].content
    assert _part(body, "comment") == "Datasheet"
    assert b'filename="ds.pdf"\r\nContent-Type: application/pdf\r\n\r\n%PDF-1.4' in body
    assert first["name"] == "ds.pdf" and first["replaced"] is False

    second = await server.add_attachment("part", 12, url, download=True)
    assert len(fake.posts) == 1
    assert second["note"] == "already attached"

    third = await server.add_attachment("part", 12, url, download=True, replace=True)
    assert len(fake.posts) == 2
    assert third["replaced"] is True
    assert len(fake.attachments) == 1


async def test_add_attachment_link_unchanged(fake: FakeInvenTree):
    fake.add(None, link="https://example.com/ds.pdf")
    result = await server.add_attachment("part", 12, "https://example.com/ds.pdf")
    assert result == {"attachment_id": None, "note": "link already attached"}
