"""Pollin Electronic (pollin.de) - no public API.

Polite, robots.txt-compliant access:
- search uses the official sitemap (Pollin's robots.txt disallows URLs with query strings,
  so the shop search is not used); the sitemap is cached for 24 h in ~/.inventree-mcp/
- product data comes from the schema.org microdata on individual product pages
- requests are serialized with a short pause between them
"""

from __future__ import annotations

import asyncio
import gzip
import html
import json
import re
import time
from pathlib import Path

import httpx

from .base import Distributor, DistributorError, DistributorPart, PriceBreak, fix_url, parse_price

BASE = "https://www.pollin.de"
SITEMAP_TTL = 24 * 3600
REQUEST_PAUSE = 1.0  # seconds between requests to pollin.de

_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "Ä": "ae", "Ö": "oe", "Ü": "ue"})
_AVAILABILITY = {
    "InStock": "in stock",
    "LimitedAvailability": "limited availability",
    "OutOfStock": "out of stock",
    "SoldOut": "sold out",
    "Discontinued": "discontinued",
    "PreOrder": "pre-order",
    "BackOrder": "back order",
}


def _text(fragment: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment))).strip()


def _meta(page: str, attr: str, name: str) -> str | None:
    m = re.search(rf'<meta[^>]*{attr}="{re.escape(name)}"[^>]*content="([^"]*)"', page)
    if not m:
        m = re.search(rf'<meta[^>]*content="([^"]*)"[^>]*{attr}="{re.escape(name)}"', page)
    return html.unescape(m.group(1)).strip() if m else None


class Pollin(Distributor):
    name = "Pollin"
    website = "https://www.pollin.de"
    description = (
        "Pollin Electronic - German electronics retailer (Pförring, Bavaria) known for low-priced "
        "components, surplus/remaining stock, kits, power supplies and hobby electronics."
    )

    def __init__(self, enabled: bool, cache_dir: Path | None = None):
        self.enabled = enabled
        self.cache_file = (cache_dir or Path.home() / ".inventree-mcp") / "pollin-sitemap.json"
        self._urls: list[str] | None = None
        self._urls_loaded = 0.0
        self._lock = asyncio.Lock()
        self._last_request = 0.0
        self._http = httpx.AsyncClient(
            timeout=30.0,
            follow_redirects=True,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; inventree-mcp/0.1; personal inventory)",
                "Accept-Language": "de",
            },
        )

    @property
    def configured(self) -> bool:
        return self.enabled

    async def _get(self, url: str) -> httpx.Response:
        async with self._lock:  # one request at a time, with a pause in between
            wait = REQUEST_PAUSE - (time.monotonic() - self._last_request)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                resp = await self._http.get(url)
            finally:
                self._last_request = time.monotonic()
        if resp.status_code >= 400:
            raise DistributorError(f"Pollin returned {resp.status_code} for {url}")
        return resp

    # ------------------------------------------------------------- sitemap
    async def _product_urls(self) -> list[str]:
        if self._urls is not None and time.time() - self._urls_loaded < SITEMAP_TTL:
            return self._urls
        if self.cache_file.exists():
            try:
                cached = json.loads(self.cache_file.read_text(encoding="utf-8"))
                if time.time() - cached["loaded"] < SITEMAP_TTL:
                    self._urls, self._urls_loaded = cached["urls"], cached["loaded"]
                    return self._urls
            except (ValueError, KeyError):
                pass
        index = (await self._get(f"{BASE}/sitemap.xml")).text
        urls: list[str] = []
        for sitemap in re.findall(r"<loc>([^<]+)</loc>", index):
            raw = (await self._get(html.unescape(sitemap))).content
            xml = gzip.decompress(raw).decode("utf-8") if raw[:2] == b"\x1f\x8b" else raw.decode("utf-8")
            urls += [u for u in re.findall(r"<loc>([^<]+)</loc>", xml) if "/p/" in u]
        if not urls:
            raise DistributorError("Pollin sitemap contained no product URLs")
        self._urls, self._urls_loaded = urls, time.time()
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        self.cache_file.write_text(json.dumps({"loaded": self._urls_loaded, "urls": urls}), encoding="utf-8")
        return urls

    async def _url_for(self, sku: str) -> str | None:
        sku = sku.strip()
        if sku.startswith("http"):
            return sku
        number = re.sub(r"\D", "", sku)
        if not number:
            return None
        for u in await self._product_urls():
            if u.rstrip("/").endswith(f"-{number}"):
                return u
        return None

    # ------------------------------------------------------------- parsing
    def _parse(self, url: str, page: str) -> DistributorPart:
        sku_m = re.search(r'itemprop="sku"[^>]*>\s*([^<\s]+)', page)
        sku = sku_m.group(1) if sku_m else url.rstrip("/").rsplit("-", 1)[-1]

        title = _meta(page, "property", "og:title") or ""
        title = re.sub(r"\s*[|-]\s*Pollin.*$", "", title).strip()

        properties = {}
        for label, value in re.findall(
            r'<th class="properties-label">(.*?)</th>\s*<td class="properties-value">(.*?)</td>', page, re.S
        ):
            label, value = _text(label).rstrip(":"), _text(value)
            if label and value:
                properties[label] = value

        pack = 1
        menge = properties.get("Menge") or ""
        m = re.match(r"([\d.]+)\s*(St|Stk|Stück)", menge)
        if m:
            pack = int(m.group(1).replace(".", "")) or 1

        price = parse_price(_meta(page, "itemprop", "price"))
        currency = _meta(page, "itemprop", "priceCurrency") or "EUR"

        avail_m = re.search(r'itemprop="availability"[^>]*href="[^"]*/(\w+)"', page)
        availability = _AVAILABILITY.get(avail_m.group(1), avail_m.group(1)) if avail_m else None
        delivery_m = re.search(r'class="delivery-information[^"]*"[^>]*>(.*?)</div>\s*</div>', page, re.S)
        delivery = _text(delivery_m.group(1)) if delivery_m else None

        datasheet = None
        pdfs = re.findall(r'<a[^>]*href="([^"]+\.pdf[^"]*)"[^>]*>(.*?)</a>', page, re.S)
        for href, label in pdfs:
            if "datenblatt" in _text(label).lower():
                datasheet = html.unescape(href)
                break
        if not datasheet and pdfs:
            datasheet = html.unescape(pdfs[0][0])

        mpn = next(
            (v for k, v in properties.items() if "hersteller" in k.lower() and ("nr" in k.lower() or "nummer" in k.lower())),
            None,
        )
        brand = _meta(page, "property", "product:brand")
        if not brand:
            b = re.search(r'itemprop="brand"[^>]*>\s*<meta itemprop="name" content="([^"]*)"', page)
            brand = html.unescape(b.group(1)) if b else None
        ean = _meta(page, "itemprop", "gtin13")
        if ean:
            properties.setdefault("EAN", ean)

        crumbs = [_text(c) for c in re.findall(r'itemprop="name"[^>]*>([^<]+)</span>\s*</a>', page)]
        category = crumbs[-1] if crumbs else None

        return DistributorPart(
            distributor=self.name,
            sku=sku,
            mpn=mpn,
            manufacturer=brand,
            description=title or _meta(page, "name", "description"),
            url=url,
            image_url=fix_url(_meta(page, "property", "og:image")),
            datasheet_url=fix_url(datasheet),
            category=category,
            stock=0 if availability in ("out of stock", "sold out", "discontinued") else None,
            availability=", ".join(filter(None, [availability, delivery])) or None,
            price_breaks=[PriceBreak(1, price, currency)] if price is not None else [],
            parameters=properties,
            pack_quantity=pack if pack > 1 else None,
        )

    # ------------------------------------------------------------- API
    async def lookup(self, sku: str) -> DistributorPart | None:
        if not self.enabled:
            raise DistributorError("Pollin is disabled (POLLIN_ENABLED=false)")
        url = await self._url_for(sku)
        if not url:
            return None
        resp = await self._get(url)
        return self._parse(str(resp.url), resp.text)

    async def search(self, query: str, limit: int = 5) -> list[DistributorPart]:
        if not self.enabled:
            raise DistributorError("Pollin is disabled (POLLIN_ENABLED=false)")
        if re.fullmatch(r"\d{5,7}", query.strip()):
            part = await self.lookup(query)
            return [part] if part else []
        q = query.lower().translate(_UMLAUTS)
        # numbers like "2,1" / "5.5" appear as "2-1" / "5-5" in Pollin's URL slugs
        phrases = [re.sub(r"[.,/]", "-", x) for x in re.findall(r"\d+(?:[.,/]\d+)+", q)]
        terms = [t for t in re.split(r"[^a-z0-9]+", re.sub(r"\d+(?:[.,/]\d+)+", " ", q)) if len(t) >= 2]
        if not terms and not phrases:
            return []
        scored = []
        for u in await self._product_urls():
            slug = u.rsplit("/p/", 1)[-1]
            words = set(slug.split("-"))
            hits = sum(2 if t in words else 1 for t in terms if t in slug)
            hits += sum(3 for ph in phrases if f"-{ph}-" in f"-{slug}-")
            if hits:
                matched_all = all(t in slug for t in terms) and all(f"-{ph}-" in f"-{slug}-" for ph in phrases)
                scored.append((matched_all, hits, -len(slug), u))
        scored.sort(reverse=True)
        results = []
        for *_, url in scored[:limit]:
            try:
                resp = await self._get(url)
                results.append(self._parse(str(resp.url), resp.text))
            except DistributorError:
                continue
        return results
