"""Mouser Search API (https://www.mouser.com/api-hub/). Requires a free API key."""

from __future__ import annotations

import httpx

from .base import fix_url, Distributor, DistributorError, DistributorPart, PriceBreak, currency_from_symbol, parse_int, parse_price

API = "https://api.mouser.com/api/v1"


class Mouser(Distributor):
    name = "Mouser"
    website = "https://www.mouser.com"
    description = (
        "Mouser Electronics - authorized global distributor of semiconductors and electronic "
        "components with a very broad catalogue and fast shipping."
    )

    def __init__(self, api_key: str | None):
        self.api_key = api_key
        self._http = httpx.AsyncClient(timeout=30.0)

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    async def _post(self, endpoint: str, body: dict) -> list[dict]:
        if not self.api_key:
            raise DistributorError("Mouser is not configured (set MOUSER_API_KEY)")
        resp = await self._http.post(f"{API}/{endpoint}", params={"apiKey": self.api_key}, json=body)
        if resp.status_code >= 400:
            raise DistributorError(f"Mouser API error {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        if data.get("Errors"):
            raise DistributorError(f"Mouser API error: {data['Errors']}")
        return (data.get("SearchResults") or {}).get("Parts") or []

    def _convert(self, p: dict) -> DistributorPart:
        breaks = []
        for pb in p.get("PriceBreaks") or []:
            price = parse_price(pb.get("Price"))
            if price is not None:
                breaks.append(PriceBreak(
                    quantity=int(pb.get("Quantity") or 1),
                    price=price,
                    currency=pb.get("Currency") or currency_from_symbol(pb.get("Price")),
                ))
        stock = parse_int(p.get("AvailabilityInStock"))
        if stock is None:
            stock = parse_int((p.get("Availability") or "").split(" ")[0]) or 0
        image = p.get("ImagePath")
        if image and image.startswith("//"):
            image = "https:" + image
        return DistributorPart(
            distributor=self.name,
            sku=p.get("MouserPartNumber") or "",
            mpn=p.get("ManufacturerPartNumber"),
            manufacturer=p.get("Manufacturer"),
            description=p.get("Description"),
            url=p.get("ProductDetailUrl"),
            image_url=image,
            datasheet_url=fix_url(p.get("DataSheetUrl")),
            category=p.get("Category"),
            stock=stock,
            price_breaks=breaks,
            parameters={
                a["AttributeName"]: a["AttributeValue"]
                for a in p.get("ProductAttributes") or []
                if a.get("AttributeName") and a.get("AttributeValue")
            },
            min_order_qty=parse_int(p.get("Min")),
            lead_time=p.get("LeadTime"),
        )

    async def search(self, query: str, limit: int = 10) -> list[DistributorPart]:
        parts = await self._post("search/keyword", {
            "SearchByKeywordRequest": {
                "keyword": query,
                "records": limit,
                "startingRecord": 0,
                "searchWithYourSignUpLanguage": "false",
            }
        })
        return [self._convert(p) for p in parts if p.get("MouserPartNumber") and p["MouserPartNumber"] != "N/A"]

    async def lookup(self, sku: str) -> DistributorPart | None:
        parts = await self._post("search/partnumber", {
            "SearchByPartRequest": {"mouserPartNumber": sku, "partSearchOptions": "Exact"}
        })
        if not parts:
            return None
        sku_l = sku.lower()
        for p in parts:  # prefer exact Mouser SKU, then exact MPN
            if (p.get("MouserPartNumber") or "").lower() == sku_l:
                return self._convert(p)
        for p in parts:
            if (p.get("ManufacturerPartNumber") or "").lower() == sku_l:
                return self._convert(p)
        return self._convert(parts[0])
