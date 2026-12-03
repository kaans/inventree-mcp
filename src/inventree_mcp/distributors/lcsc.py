"""LCSC lookup via the public (undocumented) endpoints used by lcsc.com. Best effort - may break."""

from __future__ import annotations

import httpx

from .base import fix_url, Distributor, DistributorError, DistributorPart, PriceBreak, currency_from_symbol

API = "https://wmsc.lcsc.com/ftps/wm"


class LCSC(Distributor):
    name = "LCSC"
    website = "https://www.lcsc.com"
    description = (
        "LCSC Electronics - Chinese electronic component distributor with very low prices, "
        "closely integrated with JLCPCB PCB assembly (LCSC part numbers look like C12345)."
    )

    supports_keyword_search = False  # lcsc.com blocks automated keyword searches (HTTP 403)

    def __init__(self, enabled: bool):
        self.enabled = enabled
        self._http = httpx.AsyncClient(
            timeout=30.0,
            headers={"User-Agent": "Mozilla/5.0 (compatible; inventree-mcp/0.1)", "Accept": "application/json"},
        )

    @property
    def configured(self) -> bool:
        return self.enabled

    def _convert(self, r: dict) -> DistributorPart:
        images = r.get("productImages") or []
        code = r.get("productCode") or ""
        return DistributorPart(
            distributor=self.name,
            sku=code,
            mpn=r.get("productModel"),
            manufacturer=r.get("brandNameEn"),
            description=r.get("productIntroEn") or r.get("productDescEn") or r.get("productNameEn"),
            url=f"https://www.lcsc.com/product-detail/{code}.html" if code else None,
            image_url=images[0] if images else r.get("productImageUrl"),
            datasheet_url=fix_url(r.get("pdfUrl")),
            category=r.get("catalogName") or r.get("parentCatalogName"),
            stock=int(r.get("stockNumber") or 0),
            price_breaks=[
                PriceBreak(int(pb["ladder"]), float(pb["productPrice"]), currency_from_symbol(pb.get("currencySymbol")))
                for pb in r.get("productPriceList") or []
                if pb.get("ladder") is not None and pb.get("productPrice") is not None
            ],
            parameters={
                prm["paramNameEn"]: prm["paramValueEn"]
                for prm in r.get("paramVOList") or []
                if prm.get("paramNameEn") and prm.get("paramValueEn") not in (None, "", "-")
            },
            packaging=r.get("productArrange"),
            min_order_qty=r.get("minBuyNumber"),
        )

    async def lookup(self, sku: str) -> DistributorPart | None:
        if not self.enabled:
            raise DistributorError("LCSC lookup is disabled (LCSC_ENABLED=false)")
        resp = await self._http.get(f"{API}/product/detail", params={"productCode": sku.upper()})
        if resp.status_code >= 400:
            raise DistributorError(f"LCSC lookup failed {resp.status_code}: {resp.text[:200]}")
        result = (resp.json() or {}).get("result")
        return self._convert(result) if result else None

    async def search(self, query: str, limit: int = 10) -> list[DistributorPart]:
        if not self.enabled:
            raise DistributorError("LCSC lookup is disabled (LCSC_ENABLED=false)")
        if query.upper().startswith("C") and query[1:].isdigit():
            part = await self.lookup(query)
            return [part] if part else []
        resp = await self._http.get(f"{API}/search/global", params={"keyword": query})
        if resp.status_code == 403:
            raise DistributorError(
                "LCSC blocks automated keyword searches; only lookups by LCSC part number (e.g. C25804) work"
            )
        if resp.status_code >= 400:
            raise DistributorError(f"LCSC search failed {resp.status_code}: {resp.text[:200]}")
        result = (resp.json() or {}).get("result") or {}
        products = (result.get("productSearchResultVO") or {}).get("productList") or []
        if not products and result.get("tipProductDetailUrlVO"):  # exact hit redirects to a product
            code = result["tipProductDetailUrlVO"].get("productCode")
            part = await self.lookup(code) if code else None
            return [part] if part else []
        return [self._convert(p) for p in products[:limit]]
