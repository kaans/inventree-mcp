"""Upload links: who gets in, how often, and what is stored."""

from __future__ import annotations

import asyncio
import io
import re

import httpx
import pytest
from mcp.server.mcpserver import MCPServer
from PIL import Image

from inventree_mcp import http_server, upload_links
from inventree_mcp.upload_links import BadPhoto, Links, clean_photo

TOKEN = "t" * 40


def photo(size=(40, 20), fmt="JPEG", mode="RGB", **save) -> bytes:
    out = io.BytesIO()
    Image.new(mode, size, "red").save(out, fmt, **save)
    return out.getvalue()


class FakeInvenTree:
    def __init__(self) -> None:
        self.part = {"pk": 7, "name": "<b>Board</b>", "image": None}
        self.saved: list[tuple[str, bytes]] = []
        self.fail = False

    async def get(self, path):
        assert path == "part/7/"
        return self.part

    async def request(self, method, path, files):
        assert (method, path) == ("PATCH", "part/7/")
        if self.fail:
            raise RuntimeError("secret detail")
        await asyncio.sleep(0)
        self.saved.append(("picture", files["image"][1]))

    async def upload_attachment(self, model, pk, name, content, content_type, comment):
        assert (model, pk, content_type) == ("part", 7, "image/jpeg")
        self.saved.append((comment, content))


class Site:
    def __init__(self, client, mcp, inventree):
        self.client, self.mcp, self.inventree = client, mcp, inventree

    async def link(self, **args) -> str:
        result = await self.mcp.call_tool("create_upload_link", {"part_id": 7, **args})
        url = re.search(r"https://mcp\.test(/upload/[\w-]+)", str(result)).group(1)
        assert re.fullmatch(r"/upload/[A-Za-z0-9_-]{43}", url)  # the route in the chart lets only these through
        return url


@pytest.fixture
async def site(monkeypatch):
    monkeypatch.setenv("INVENTREE_MCP_PUBLIC_URL", "https://mcp.test/")
    mcp, inventree = MCPServer("test"), FakeInvenTree()
    app = http_server.build_app(mcp, TOKEN, host="0.0.0.0", api=lambda: inventree)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://mcp.test") as client:
        yield Site(client, mcp, inventree)


async def test_one_photo_per_link(site):
    url = await site.link()
    for _ in range(2):  # opening it, or a preview of it in a chat, does not use it up
        assert (await site.client.get(url)).status_code == 200
    assert (await site.client.post(url, content=photo())).status_code == 200
    assert (await site.client.post(url, content=photo())).status_code == 404
    assert (await site.client.get(url)).status_code == 404
    assert [kind for kind, _ in site.inventree.saved] == ["picture"]


async def test_two_uploads_at_once_store_one(site):
    url = await site.link()
    codes = [r.status_code for r in await asyncio.gather(*(site.client.post(url, content=photo()) for _ in range(3)))]
    assert codes.count(200) == 1 and len(site.inventree.saved) == 1


async def test_log_says_where_the_time_went_but_not_the_link(site, caplog):
    url = await site.link()
    with caplog.at_level("INFO", logger="inventree_mcp"):
        await site.client.post(url, content=photo(), headers={"X-Original-Bytes": "5000", "X-Prepare-Ms": "1 forged"})
    assert "original 5000 bytes, prepared on the device in ? ms" in caplog.text
    assert url.rsplit("/", 1)[1] not in caplog.text and "forged" not in caplog.text


async def test_command_for_photos_from_the_chat(site):
    result = (await site.mcp.call_tool("create_upload_link", {"part_id": 7})).content[0].text
    assert re.search(r"curl -sS --data-binary @PHOTO.jpg -H 'Content-Type: image/jpeg' 'https://mcp.test/upload/[\w-]{43}'", result)


async def test_attachment_with_comment(site):
    await site.client.post(await site.link(kind="attachment", comment="back side"), content=photo())
    assert site.inventree.saved[0][0] == "back side"


async def test_guessed_links(site):
    for path in ("/upload/", "/upload/x", "/upload/" + "a" * 43, "/upload/../mcp", "/uploads", "/upload"):
        assert (await site.client.get(path)).status_code in (401, 404), path
    assert (await site.client.post("/mcp", json={})).status_code == 401


async def test_page_is_safe_to_show(site):
    site.inventree.part["image"] = "/media/old.jpg"
    r = await site.client.get(await site.link())
    assert "&lt;b&gt;Board" in r.text and "<b>Board" not in r.text
    assert "replaces" in r.text
    assert r.headers["referrer-policy"] == "no-referrer" and r.headers["cache-control"] == "no-store"
    assert "default-src 'none'" in r.headers["content-security-policy"]


async def test_bad_files_can_be_tried_again_but_not_forever(site):
    url = await site.link()
    for _ in range(upload_links.MAX_ATTEMPTS):
        assert (await site.client.post(url, content=b"<svg/>")).status_code == 400
    assert (await site.client.post(url, content=photo())).status_code == 404
    assert not site.inventree.saved


async def test_too_large(site, monkeypatch):
    monkeypatch.setattr(upload_links, "MAX_BYTES", 100)
    r = await site.client.post(await site.link(), content=photo((500, 500)))
    assert r.status_code == 400 and "larger" in r.json()["error"]


async def test_inventree_refuses(site):
    url = await site.link()
    site.inventree.fail = True
    r = await site.client.post(url, content=photo())
    assert r.status_code == 502 and "secret" not in r.text
    site.inventree.fail = False
    assert (await site.client.post(url, content=photo())).status_code == 200


def test_links_expire_and_are_limited(monkeypatch):
    now = [0.0]
    links = Links(lambda: now[0])
    token = links.create(1, "x", "picture", "", False)
    now[0] = upload_links.LIFETIME - 1
    assert links.find(token)
    now[0] = upload_links.LIFETIME
    assert links.find(token) is None
    tokens = {links.create(1, "x", "picture", "", False) for _ in range(upload_links.MAX_LINKS)}
    assert len(tokens) == upload_links.MAX_LINKS
    with pytest.raises(ValueError, match="Too many"):
        links.create(1, "x", "picture", "", False)


def test_photo_is_upright_small_and_without_metadata():
    exif = Image.Exif()
    exif[0x0112] = 6  # turned by 90 degrees
    exif[0x010F] = "PhoneMaker"
    exif.get_ifd(0x8825)[1] = "N"
    original = photo((4000, 3000), exif=exif)
    assert b"PhoneMaker" in original
    result = clean_photo(original)
    with Image.open(io.BytesIO(result)) as img:
        assert (img.format, img.size) == ("JPEG", (1200, 1600))
        assert not img.getexif()
    assert b"PhoneMaker" not in result and b"Exif" not in result


@pytest.mark.parametrize("content", [photo(fmt="PNG", mode="RGBA"), photo(fmt="WEBP"), photo(fmt="PNG", mode="P"), photo(mode="L")])
def test_formats(content):
    assert clean_photo(content).startswith(b"\xff\xd8")


@pytest.mark.parametrize("content", [b"", b"x" * 100, photo(fmt="GIF"), photo(fmt="BMP"), photo((400, 400))[:200]])
def test_refused_formats(content):
    with pytest.raises(BadPhoto):
        clean_photo(content)


@pytest.mark.parametrize("fmt, limit", [("JPEG", "MAX_PIXELS"), ("PNG", "MAX_PIXELS_OTHER")])
def test_too_many_pixels(monkeypatch, fmt, limit):
    monkeypatch.setattr(upload_links, limit, 100)
    with pytest.raises(BadPhoto, match="pixels"):
        clean_photo(photo(fmt=fmt))


async def test_not_offered_without_a_public_address(monkeypatch):
    monkeypatch.delenv("INVENTREE_MCP_PUBLIC_URL", raising=False)
    mcp = MCPServer("test")
    http_server.build_app(mcp, TOKEN, api=FakeInvenTree)
    assert not await mcp.list_tools()


def test_link_stays_out_of_the_log():
    import logging
    record = logging.LogRecord("uvicorn.access", 20, "", 0, '%s - "%s %s HTTP/%s" %d', ("ip", "GET", "/upload/abc", "1.1", 200), None)
    assert not http_server._AccessLog().filter(record)
