"""Thin async client for the InvenTree REST API."""

from __future__ import annotations

import hashlib
import mimetypes
import socket
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from .config import STATE_DIR, Settings

USER_AGENT = "inventree-mcp/0.1"


class InvenTreeError(RuntimeError):
    """status: InvenTree's HTTP status, if it answered."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class _Pictures(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "meta" and (a.get("property") or a.get("name") or "").lower() in ("og:image", "twitter:image"):
            self.urls.append(a.get("content") or "")
        elif tag == "img":
            self.urls += [a.get("data-src") or "", a.get("src") or ""]


def page_pictures(html: str, page_url: str, limit: int = 30) -> list[str]:
    """Addresses of the pictures on a web page, without inline ones and SVG (icons, logos)."""
    parser = _Pictures()
    parser.feed(html)
    urls = (urljoin(page_url, u.strip()) for u in parser.urls if u.strip())
    wanted = (u for u in urls if u.startswith(("http://", "https://")) and not urlparse(u).path.lower().endswith(".svg"))
    return list(dict.fromkeys(wanted))[:limit]


class InvenTreeClient:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        """transport replaces the network for both HTTP clients (used by the tests)."""
        self.settings = settings
        self._token = settings.inventree_token
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if settings.inventree_internal_url:
            # InvenTree answers only to the host names it knows.
            public = httpx.URL(settings.inventree_url)
            headers |= {"Host": public.netloc.decode(), "X-Forwarded-Proto": public.scheme}
        self._http = httpx.AsyncClient(
            base_url=f"{settings.inventree_internal_url or settings.inventree_url}/api/",
            timeout=30.0,
            verify=settings.verify_ssl,
            headers=headers,
            follow_redirects=True,
            transport=transport,
        )
        # Separate client for downloading pictures etc. from the internet
        self._web = httpx.AsyncClient(
            timeout=30.0,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (compatible; inventree-mcp/0.1)"},
            transport=transport,
        )

    # ------------------------------------------------------------------ auth
    def _token_cache_file(self) -> Path:
        key = hashlib.sha256(
            f"{self.settings.inventree_url}|{self.settings.inventree_username}".encode()
        ).hexdigest()[:16]
        return STATE_DIR / f"token-{key}"

    async def _ensure_token(self) -> None:
        """Use INVENTREE_TOKEN, else a cached token, else create a named API token via login.

        InvenTree >= 1.x stores tokens hashed and only reveals a token once, so a token created
        from username/password is cached in ~/.inventree-mcp/ and reused across restarts.
        """
        if self._token:
            return
        s = self.settings
        if not (s.inventree_username and s.inventree_password):
            raise InvenTreeError(
                "No InvenTree credentials: set INVENTREE_TOKEN or INVENTREE_USERNAME/INVENTREE_PASSWORD"
            )
        cache = self._token_cache_file()
        if cache.exists():
            token = cache.read_text().strip()
            check = await self._http.get("user/me/", headers={"Authorization": f"Token {token}"})
            if check.status_code == 200:
                self._token = token
                return
        resp = await self._http.get(
            "user/token/",
            params={"name": f"inventree-mcp {socket.gethostname()} {int(time.time())}"},
            auth=(s.inventree_username, s.inventree_password),
        )
        if resp.status_code != 200:
            raise InvenTreeError(f"Login to InvenTree failed ({resp.status_code}): {resp.text[:300]}")
        self._token = resp.json()["token"]
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(self._token)
        try:
            cache.chmod(0o600)
        except OSError:
            pass

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
    ) -> Any:
        await self._ensure_token()
        path = path.lstrip("/")
        if params:
            params = {k: v for k, v in params.items() if v is not None}
            params = {k: (str(v).lower() if isinstance(v, bool) else v) for k, v in params.items()}
        resp = await self._http.request(
            method,
            path,
            params=params,
            json=json,
            data=data,
            files=files,
            headers={"Authorization": f"Token {self._token}"},
        )
        if resp.status_code >= 400:
            try:
                detail = resp.json()
            except ValueError:
                detail = resp.text[:500]
            raise InvenTreeError(f"{method} /api/{path} failed ({resp.status_code}): {detail}", resp.status_code)
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    async def get(self, path: str, **params: Any) -> Any:
        return await self.request("GET", path, params=params)

    async def post(self, path: str, payload: dict[str, Any]) -> Any:
        return await self.request("POST", path, json=payload)

    async def patch(self, path: str, payload: dict[str, Any]) -> Any:
        return await self.request("PATCH", path, json=payload)

    async def delete(self, path: str) -> Any:
        return await self.request("DELETE", path)

    async def list(self, path: str, limit: int = 50, **params: Any) -> tuple[list[dict], int]:
        """Return (results, total_count) for a paginated list endpoint."""
        data = await self.get(path, limit=limit, offset=params.pop("offset", 0), **params)
        if isinstance(data, dict) and "results" in data:
            return data["results"], data.get("count", len(data["results"]))
        return data, len(data)

    async def list_all(self, path: str, page_size: int = 200, max_items: int = 5000, **params: Any) -> list[dict]:
        items: list[dict] = []
        offset = 0
        while True:
            page, total = await self.list(path, limit=page_size, offset=offset, **params)
            items.extend(page)
            offset += len(page)
            if not page or offset >= total or len(items) >= max_items:
                return items

    # ------------------------------------------------------------- uploads
    async def download(self, url: str) -> tuple[bytes, str, str]:
        """Download a file from the internet. Returns (content, filename, content_type)."""
        resp = await self._web.get(url)
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "application/octet-stream").split(";")[0].strip()
        name = urlparse(str(resp.url)).path.rsplit("/", 1)[-1] or "file"
        if "." not in name:
            name += mimetypes.guess_extension(content_type) or ""
        return resp.content, name, content_type

    async def upload_image(self, path: str, image_url: str) -> Any:
        """Download an image and attach it to the object at `path` (e.g. 'part/12/').

        For a web page it fails with the pictures on it, so that the caller can choose: the one a page
        names for previews is often just the site's logo."""
        content, name, content_type = await self.download(image_url)
        if content_type in ("text/html", "application/xhtml+xml"):
            pictures = page_pictures(content.decode("utf-8", "replace"), str(image_url))
            found = "Pictures on it, call again with the right one:\n" + "\n".join(pictures) if pictures else "It names no pictures."
            raise InvenTreeError(f"{image_url} is a web page, not a picture. {found}")
        if not content_type.startswith("image/"):
            raise InvenTreeError(f"URL did not return an image (content-type {content_type})")
        return await self.request("PATCH", path, files={"image": (name, content, content_type)})

    async def upload_attachment(
        self,
        model_type: str,
        model_id: int,
        name: str,
        content: bytes,
        content_type: str,
        comment: str = "",
    ) -> dict:
        """POST attachment/ as multipart; returns InvenTree's attachment record."""
        return await self.request(
            "POST",
            "attachment/",
            data={"model_type": model_type, "model_id": str(model_id), "comment": comment},
            files={"attachment": (name, content, content_type)},
        )

    async def aclose(self) -> None:
        await self._http.aclose()
        await self._web.aclose()
