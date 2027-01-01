"""Upload links: a page on which someone adds one photo to one part, for clients that cannot send files.

The address is the only key: 256 random bits, for one upload, for a few minutes. Links live in memory
only, so a restart ends them.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime
from html import escape
from typing import Any, Callable, Literal

from PIL import Image, ImageOps
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

_log = logging.getLogger(__name__)

PREFIX = "/upload/"
LIFETIME = 15 * 60
MAX_LINKS = 50
MAX_ATTEMPTS = 5
MAX_BYTES = 25_000_000
MAX_PIXELS = 60_000_000  # JPEG, decoded at a smaller size
MAX_PIXELS_OTHER = 25_000_000  # needs 8 bytes of memory per pixel
LONGEST_SIDE = 1600

Kind = Literal["picture", "attachment"]


@dataclass
class Link:
    part_id: int
    part_name: str
    kind: Kind
    comment: str
    replaces: bool
    expires: float
    attempts: int = 0
    busy: bool = False


class Links:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._links: dict[str, Link] = {}

    @staticmethod
    def _key(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def _drop_expired(self) -> None:
        now = self._clock()
        self._links = {k: v for k, v in self._links.items() if v.expires > now}

    def create(self, part_id: int, part_name: str, kind: Kind, comment: str, replaces: bool) -> str:
        self._drop_expired()
        if len(self._links) >= MAX_LINKS:
            raise ValueError("Too many open upload links; use one of them or wait until they expire")
        token = secrets.token_urlsafe(32)
        self._links[self._key(token)] = Link(part_id, part_name, kind, comment, replaces, self._clock() + LIFETIME)
        return token

    def find(self, token: str) -> Link | None:
        self._drop_expired()
        return self._links.get(self._key(token))

    def close(self, token: str) -> None:
        self._links.pop(self._key(token), None)


class BadPhoto(ValueError):
    """The message is shown on the page."""


def clean_photo(content: bytes) -> bytes:
    """Re-encoded as JPEG: upright, at most LONGEST_SIDE, without metadata such as the place."""
    try:
        with Image.open(io.BytesIO(content), formats=["JPEG", "PNG", "WEBP"]) as img:
            if img.width * img.height > (MAX_PIXELS if img.format == "JPEG" else MAX_PIXELS_OTHER):
                raise BadPhoto("The photo has too many pixels.")
            img.draft("RGB", (LONGEST_SIDE, LONGEST_SIDE))  # JPEG: decodes at a smaller size, saves memory
            orientation = img.getexif().get(0x0112, 1)
            img.thumbnail((LONGEST_SIDE, LONGEST_SIDE))
            rgba = img.convert("RGBA")
        rgba.getexif()[0x0112] = orientation
        rgba = ImageOps.exif_transpose(rgba)
        out = Image.new("RGB", rgba.size, "white")
        out.paste(rgba, mask=rgba.getchannel("A"))
    except BadPhoto:
        raise
    except Exception as exc:  # noqa: BLE001 - Pillow raises many kinds for broken files
        raise BadPhoto("This is not a photo the server can read (JPEG, PNG or WebP).") from exc
    buffer = io.BytesIO()
    out.save(buffer, "JPEG", quality=88, optimize=True)
    return buffer.getvalue()


async def _read_body(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BYTES:
            raise BadPhoto(f"The photo is larger than {MAX_BYTES // 1_000_000} MB.")
    return bytes(body)


def _number(request: Request, header: str) -> str:
    """What the page reports, for the log. Anyone can send it, so only plain digits get through."""
    value = request.headers.get(header, "")
    return value if value.isascii() and value.isdigit() and len(value) < 12 else "?"


def _page(title: str, body: str, script: str = "", status: int = 200) -> Response:
    nonce = secrets.token_urlsafe(16)
    html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title>
<style nonce="{nonce}">
:root {{ color-scheme: light dark; }}
[hidden] {{ display: none !important; }}
body {{ font: 17px/1.5 system-ui, sans-serif; max-width: 30rem; margin: 0 auto; padding: 1.5rem; }}
h1 {{ font-size: 1.4rem; overflow-wrap: anywhere; }}
label, button {{ display: block; box-sizing: border-box; width: 100%; margin: .8rem 0; padding: .9rem; font: inherit;
  text-align: center; border: 1px solid #1565c0; border-radius: .6rem; background: none; color: inherit; cursor: pointer; }}
button {{ background: #1565c0; color: #fff; }}
button:disabled {{ opacity: .45; }}
label:focus-within {{ outline: 3px solid #64a8f0; }}
input {{ position: absolute; opacity: 0; width: 1px; height: 1px; }}
img {{ display: block; max-width: 100%; max-height: 50vh; margin: 1rem auto; border-radius: .6rem; }}
</style></head><body>{body}{f'<script nonce="{nonce}">{script}</script>' if script else ''}</body></html>"""
    return HTMLResponse(html, status, headers={
        "Content-Security-Policy": f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
        "img-src blob:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        **_HEADERS,
    })


_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
}

# The phone makes the photo small before it is sent; if it cannot, the original goes out.
_SCRIPT = """
const $ = id => document.getElementById(id);
let photo = null, shown = null;
for (const id of ['camera', 'gallery']) $(id).addEventListener('change', e => {
  photo = e.target.files[0] || photo;
  if (!photo) return;
  if (shown) URL.revokeObjectURL(shown);
  $('preview').src = shown = URL.createObjectURL(photo);
  $('preview').hidden = false; $('send').disabled = false; $('status').textContent = '';
});
const mb = n => (n / 1e6).toFixed(1) + ' MB';
async function smaller(file) {
  const ways = [() => createImageBitmap(file, {imageOrientation: 'from-image'}),
    async () => { await $('preview').decode(); return $('preview'); }];
  for (const way of ways) try {
    const image = await way();
    const width = image.naturalWidth || image.width, height = image.naturalHeight || image.height;
    const scale = Math.min(1, LONGEST / Math.max(width, height));
    const canvas = document.createElement('canvas');
    canvas.width = Math.round(width * scale); canvas.height = Math.round(height * scale);
    const c = canvas.getContext('2d');
    c.fillStyle = '#fff'; c.fillRect(0, 0, canvas.width, canvas.height);
    c.drawImage(image, 0, 0, canvas.width, canvas.height);
    if (image.close) image.close();
    const small = await new Promise(done => canvas.toBlob(done, 'image/jpeg', 0.85));
    if (small) return small;
  } catch { /* the next way */ }
  return file;
}
function send(body, prepared) {
  return new Promise((done, failed) => {
    const r = new XMLHttpRequest();
    r.open('POST', location.pathname); r.responseType = 'json';
    r.setRequestHeader('Content-Type', 'application/octet-stream');
    r.setRequestHeader('X-Original-Bytes', photo.size); r.setRequestHeader('X-Prepare-Ms', prepared);
    r.upload.onprogress = e => { if (e.lengthComputable)
      $('status').textContent = 'Uploading ' + mb(e.total) + ': ' + Math.round(100 * e.loaded / e.total) + ' %'; };
    r.upload.onload = () => { $('status').textContent = 'Saving in InvenTree…'; };
    r.onload = () => done(r); r.onerror = failed; r.send(body);
  });
}
$('send').addEventListener('click', async () => {
  const inputs = document.querySelectorAll('input');
  $('send').disabled = true; inputs.forEach(i => i.disabled = true); $('status').textContent = 'Preparing the photo…';
  try {
    const start = performance.now(), body = await smaller(photo);
    const r = await send(body, Math.round(performance.now() - start));
    if (r.status === 200) { $('form').hidden = true; $('status').textContent = 'Saved. You can close this page.'; return; }
    $('status').textContent = (r.response || {}).error || 'The upload failed (' + r.status + ').';
  } catch { $('status').textContent = 'No connection. Try again.'; }
  $('send').disabled = false; inputs.forEach(i => i.disabled = false);
});
""".replace("LONGEST", str(LONGEST_SIDE))


def _form(link: Link) -> Response:
    what = "Photo for the part" if link.kind == "picture" else "Photo to attach to the part"
    warning = "<p><strong>It replaces the part's current picture.</strong></p>" if link.replaces else ""
    return _page("Add a photo", f"""<p>{what}</p><h1>{escape(link.part_name)}</h1>{warning}
<div id="form"><label>Take a photo<input id="camera" type="file" accept="image/*" capture="environment"></label>
<label>Choose a photo<input id="gallery" type="file" accept="image/*"></label>
<img id="preview" alt="Your photo" hidden><button id="send" disabled>Upload</button></div>
<p id="status" role="status"></p>""", _SCRIPT)


def install(app: Starlette, mcp: Any, api: Callable[[], Any], public_url: str, links: Links | None = None) -> Links:
    """Adds the page to the app and the tool that creates links to the MCP server."""
    links = links or Links()
    one_at_a_time = asyncio.Semaphore(1)  # decoding needs memory

    async def page(request: Request) -> Response:
        token = request.path_params["token"]
        link = links.find(token)
        if link is None:
            if request.method == "POST":
                return JSONResponse({"error": "This link has expired or was used already."}, 404, headers=_HEADERS)
            return _page("Link not valid", "<h1>This link has expired or was used already</h1>"
                         "<p>Ask Claude for a new one.</p>", status=404)
        if request.method != "POST":
            return _form(link)
        if link.busy:
            return JSONResponse({"error": "An upload is running already."}, 409, headers=_HEADERS)
        link.busy = True
        link.attempts += 1
        try:
            async with one_at_a_time:
                start = time.monotonic()
                body = await _read_body(request)
                received = time.monotonic()
                photo = await asyncio.to_thread(clean_photo, body)
                cleaned = time.monotonic()
            await _save(api(), link, photo)
            _log.info(
                "Photo for part %s: original %s bytes, prepared on the device in %s ms; received %d bytes in %.1f s, "
                "processed in %.1f s, saved %d bytes in InvenTree in %.1f s",
                link.part_id, _number(request, "x-original-bytes"), _number(request, "x-prepare-ms"),
                len(body), received - start, cleaned - received, len(photo), time.monotonic() - cleaned,
            )
        except BadPhoto as exc:
            return JSONResponse({"error": str(exc)}, 400, headers=_HEADERS)
        except Exception:  # noqa: BLE001
            _log.exception("Saving an uploaded photo for part %s failed", link.part_id)
            return JSONResponse({"error": "InvenTree did not accept the photo."}, 502, headers=_HEADERS)
        else:
            links.close(token)
            return JSONResponse({"status": "saved"}, headers=_HEADERS)
        finally:
            link.busy = False
            if link.attempts >= MAX_ATTEMPTS:
                links.close(token)

    app.add_route(PREFIX + "{token}", page, methods=["GET", "POST"])

    async def create_upload_link(part_id: int, kind: Kind = "picture", comment: str = "") -> dict:
        """Create a link with which a photo from the user's phone, computer or this chat gets to a part. It works
        once and for 15 minutes. If the photo is attached to the chat and you can run code that finds it as a file,
        upload it yourself with the returned command. If the file is missing or the network refuses, do not try
        other ways: show the user the full link, which opens a page to take or choose the photo. kind: "picture" sets the part's main
        picture (tell the user if it replaces one), "attachment" adds the photo to the part's attachments."""
        part = await api().get(f"part/{part_id}/")
        replaces = kind == "picture" and bool(part.get("image"))
        token = links.create(part_id, str(part.get("name") or part_id), kind, comment[:250], replaces)
        url = f"{public_url.rstrip('/')}{PREFIX}{token}"
        return {
            "url": url,
            "part": part.get("name"),
            "kind": kind,
            "replaces_current_picture": replaces,
            "valid_minutes": LIFETIME // 60,
            "upload_command": f"curl -sS --data-binary @PHOTO.jpg -H 'Content-Type: image/jpeg' '{url}'",
        }

    mcp.add_tool(create_upload_link)
    return links


async def _save(client: Any, link: Link, photo: bytes) -> None:
    name = f"photo-{link.part_id}-{datetime.now():%Y%m%d-%H%M%S}.jpg"
    if link.kind == "picture":
        await client.request("PATCH", f"part/{link.part_id}/", files={"image": (name, photo, "image/jpeg")})
    else:
        await client.upload_attachment("part", link.part_id, name, photo, "image/jpeg", link.comment)
