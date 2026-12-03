"""DigiKey Product Information API v4 (https://developer.digikey.com/). Uses OAuth2 client credentials."""

from __future__ import annotations

import time
from collections import Counter
from typing import Any
from urllib.parse import quote

import httpx

from .. import similarity
from .base import Distributor, DistributorError, DistributorPart, PriceBreak, fix_url

API = "https://api.digikey.com"


class DigiKey(Distributor):
    name = "DigiKey"
    website = "https://www.digikey.com"
    description = (
        "DigiKey Electronics - authorized distributor of electronic components with one of the "
        "largest in-stock selections, detailed parametric search and fast worldwide shipping."
    )

    supports_parametric = True

    def __init__(self, client_id: str | None, client_secret: str | None, site: str, language: str, currency: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self.site, self.language, self.currency = site, language, currency
        self._token: str | None = None
        self._token_expiry = 0.0
        self._http = httpx.AsyncClient(timeout=30.0)

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    async def _headers(self) -> dict[str, str]:
        if not self.configured:
            raise DistributorError("DigiKey is not configured (set DIGIKEY_CLIENT_ID / DIGIKEY_CLIENT_SECRET)")
        if not self._token or time.time() > self._token_expiry - 60:
            resp = await self._http.post(f"{API}/v1/oauth2/token", data={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "grant_type": "client_credentials",
            })
            if resp.status_code >= 400:
                raise DistributorError(f"DigiKey auth failed {resp.status_code}: {resp.text[:300]}")
            tok = resp.json()
            self._token = tok["access_token"]
            self._token_expiry = time.time() + int(tok.get("expires_in", 600))
        return {
            "Authorization": f"Bearer {self._token}",
            "X-DIGIKEY-Client-Id": self.client_id or "",
            "X-DIGIKEY-Locale-Site": self.site,
            "X-DIGIKEY-Locale-Language": self.language,
            "X-DIGIKEY-Locale-Currency": self.currency,
        }

    def _convert(self, p: dict, preferred_sku: str | None = None) -> list[DistributorPart]:
        """A DigiKey product has several packaging variations, each with its own DigiKey SKU."""
        desc = p.get("Description") or {}
        leaf = self._leaf_category(p.get("Category") or {})
        common = dict(
            distributor=self.name,
            mpn=p.get("ManufacturerProductNumber"),
            manufacturer=(p.get("Manufacturer") or {}).get("Name"),
            description=desc.get("ProductDescription") or desc.get("DetailedDescription"),
            url=fix_url(p.get("ProductUrl")),
            image_url=fix_url(p.get("PhotoUrl")),
            datasheet_url=fix_url(p.get("DatasheetUrl")),
            category=leaf.get("Name"),
            parameters={
                prm["ParameterText"]: prm["ValueText"]
                for prm in p.get("Parameters") or []
                if prm.get("ParameterText") and prm.get("ValueText") not in (None, "", "-")
            },
            meta={
                "category_id": leaf.get("CategoryId"),
                # parameter name -> (ParameterId, ValueId), used for "same parameters" searches
                "parameter_ids": {
                    prm["ParameterText"]: (prm.get("ParameterId"), prm.get("ValueId"))
                    for prm in p.get("Parameters") or []
                    if prm.get("ParameterText") and prm.get("ValueId") not in (None, "", "-")
                },
            },
        )
        out = []
        for v in p.get("ProductVariations") or []:
            sku = v.get("DigiKeyProductNumber")
            if not sku:
                continue
            out.append(DistributorPart(
                sku=sku,
                stock=int(v.get("QuantityAvailableforPackageType") or p.get("QuantityAvailable") or 0),
                price_breaks=[
                    PriceBreak(int(pb["BreakQuantity"]), float(pb["UnitPrice"]), self.currency)
                    for pb in v.get("StandardPricing") or []
                ],
                packaging=(v.get("PackageType") or {}).get("Name"),
                min_order_qty=v.get("MinimumOrderQuantity"),
                **common,
            ))
        if preferred_sku:
            out.sort(key=lambda d: d.sku.lower() != preferred_sku.lower())
        else:  # prefer cut tape (useful for hobby quantities), then most stock
            out.sort(key=lambda d: ("cut tape" not in (d.packaging or "").lower(), -(d.stock or 0)))
        return out

    async def search(self, query: str, limit: int = 10) -> list[DistributorPart]:
        resp = await self._http.post(
            f"{API}/products/v4/search/keyword",
            headers=await self._headers(),
            json={"Keywords": query, "Limit": limit, "Offset": 0},
        )
        if resp.status_code >= 400:
            raise DistributorError(f"DigiKey search failed {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        products = (data.get("ExactMatches") or []) + (data.get("Products") or [])
        results, seen = [], set()
        for p in products:
            variants = self._convert(p)
            if variants and variants[0].sku not in seen:
                seen.add(variants[0].sku)
                results.append(variants[0])
        return results[:limit]

    async def lookup(self, sku: str) -> DistributorPart | None:
        resp = await self._http.get(
            f"{API}/products/v4/search/{quote(sku, safe='')}/productdetails",
            headers=await self._headers(),
        )
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise DistributorError(f"DigiKey lookup failed {resp.status_code}: {resp.text[:300]}")
        variants = self._convert(resp.json().get("Product") or {}, preferred_sku=sku)
        return variants[0] if variants else None

    # ------------------------------------------------------------------ parametric search
    @staticmethod
    def _leaf_category(cat: dict) -> dict:
        while cat.get("ChildCategories"):
            cat = cat["ChildCategories"][0]
        return cat

    def _site_url(self, path: str | None) -> str | None:
        if not path:
            return None
        if path.startswith("http"):
            return path
        domain = {"DE": "digikey.de", "AT": "digikey.at", "CH": "digikey.ch", "UK": "digikey.co.uk"}.get(
            self.site.upper(), "digikey.com"
        )
        return f"https://www.{domain}{path}"

    async def _keyword(self, body: dict[str, Any]) -> dict:
        resp = await self._http.post(
            f"{API}/products/v4/search/keyword", headers=await self._headers(), json=body
        )
        if resp.status_code >= 400:
            raise DistributorError(f"DigiKey search failed {resp.status_code}: {resp.text[:300]}")
        return resp.json()

    async def resolve_category(self, keywords: str | None, category: str | int | None) -> dict | None:
        """Find the leaf category: by id, by name, or the most common category of a keyword search."""
        if category not in (None, "") and str(category).isdigit():
            return {"id": int(category), "name": None}
        query = str(category) if category else (keywords or "")
        if not query:
            return None
        data = await self._keyword({"Keywords": query, "Limit": 25, "Offset": 0})
        leaves = [self._leaf_category(p.get("Category") or {}) for p in data.get("Products") or []]
        leaves = [c for c in leaves if c.get("CategoryId")]
        if not leaves:
            return None
        if category:  # prefer a category whose name contains the requested name
            named = [c for c in leaves if str(category).lower() in (c.get("Name") or "").lower()]
            leaves = named or leaves
        (cid, name), _ = Counter((c["CategoryId"], c.get("Name")) for c in leaves).most_common(1)[0]
        return {"id": cid, "name": name}

    async def filter_options(self, category_id: int, keywords: str = "") -> tuple[list[dict], int]:
        """Parametric filters (ParameterId, ParameterName, FilterValues) available in a category."""
        data = await self._keyword({
            "Keywords": keywords or "",
            "Limit": 1,
            "Offset": 0,
            "FilterOptionsRequest": {"CategoryFilter": [{"Id": str(category_id)}]},
        })
        return (data.get("FilterOptions") or {}).get("ParametricFilters") or [], int(data.get("ProductsCount") or 0)

    @staticmethod
    def match_filters(
        available: list[dict], filters: dict[str, Any]
    ) -> tuple[list[dict], list[dict], list[dict]]:
        """Map user filters {name: spec | [specs]} onto DigiKey ParameterIds/ValueIds.

        Returns (parameter_filters for the API, applied (readable), unmatched)."""
        by_name = {f.get("ParameterName"): f for f in available if f.get("ParameterName")}
        api_filters, applied, unmatched = [], [], []
        for wanted, spec in filters.items():
            specs = [str(x) for x in spec] if isinstance(spec, (list, tuple)) else [str(spec)]
            candidates = similarity.candidate_param_names(wanted, list(by_name))
            if not candidates:
                unmatched.append({"filter": wanted, "reason": "no such parameter in this category",
                                  "parameters": sorted(by_name)[:40]})
                continue
            done = False
            for pname in candidates:
                values = by_name[pname].get("FilterValues") or []
                hits = [v for v in values if any(similarity.value_matches(sp, v.get("ValueName", "")) for sp in specs)]
                if not hits:
                    hits = [v for v in values if any(similarity.value_contains(sp, v.get("ValueName", "")) for sp in specs)]
                if hits:
                    hits = sorted(hits, key=lambda v: -(v.get("ProductCount") or 0))[:200]
                    api_filters.append({
                        "ParameterId": by_name[pname]["ParameterId"],
                        "FilterValues": [{"Id": v["ValueId"]} for v in hits],
                    })
                    applied.append({"filter": wanted, "parameter": pname, "values": [v["ValueName"] for v in hits][:15],
                                    "value_count": len(hits)})
                    done = True
                    break
            if not done:
                values = by_name[candidates[0]].get("FilterValues") or []
                top = sorted(values, key=lambda v: -(v.get("ProductCount") or 0))[:25]
                unmatched.append({"filter": wanted, "parameter": candidates[0], "reason": f"no value matches {specs}",
                                  "common_values": [v["ValueName"] for v in top]})
        return api_filters, applied, unmatched

    async def parametric_search(
        self,
        keywords: str = "",
        filters: dict[str, Any] | None = None,
        category: str | int | None = None,
        in_stock_only: bool = True,
        sort: str = "price",
        limit: int = 10,
        raw_parameter_filters: list[dict] | None = None,
    ) -> dict:
        cat = await self.resolve_category(keywords, category)
        if not cat:
            raise DistributorError(
                "Could not determine a DigiKey category - give English keywords (e.g. 'DC power jack') or a category"
            )
        api_filters, applied, unmatched = list(raw_parameter_filters or []), [], []
        if filters:
            available, _ = await self.filter_options(cat["id"])
            matched, applied, unmatched = self.match_filters(available, filters)
            api_filters += matched
        cat_filter = [{"Id": str(cat["id"])}]
        body: dict[str, Any] = {
            "Keywords": keywords if not filters and not raw_parameter_filters else "",
            "Limit": min(limit, 50),
            "Offset": 0,
            "FilterOptionsRequest": {"CategoryFilter": cat_filter},
        }
        if in_stock_only:
            body["FilterOptionsRequest"]["SearchOptions"] = ["InStock"]
        if api_filters:
            body["FilterOptionsRequest"]["ParameterFilterRequest"] = {
                "CategoryFilter": {"Id": str(cat["id"])}, "ParameterFilters": api_filters,
            }
        if sort in ("price", "stock"):
            body["SortOptions"] = {
                "Field": "Price" if sort == "price" else "QuantityAvailable",
                "SortOrder": "Ascending" if sort == "price" else "Descending",
            }
        data = await self._keyword(body)
        results = []
        for p in data.get("Products") or []:
            variants = self._convert(p)
            if variants:
                results.append(variants[0])
        return {
            "category": cat,
            "total_matches": data.get("ProductsCount"),
            "applied_filters": applied,
            "unmatched_filters": unmatched,
            "results": results,
        }

    async def substitutions(self, sku: str) -> list[dict]:
        """DigiKey's own list of direct / similar substitutes for a product."""
        resp = await self._http.get(
            f"{API}/products/v4/search/{quote(sku, safe='')}/substitutions", headers=await self._headers()
        )
        if resp.status_code == 404:
            return []
        if resp.status_code >= 400:
            raise DistributorError(f"DigiKey substitutions failed {resp.status_code}: {resp.text[:300]}")
        seen, out = set(), []
        for s in resp.json().get("ProductSubstitutes") or []:
            mpn = s.get("ManufacturerProductNumber")
            key = (mpn, (s.get("Manufacturer") or {}).get("Name"))
            if not mpn or key in seen:  # one entry per product, not per packaging variant
                continue
            seen.add(key)
            out.append({
                "substitute_type": s.get("SubstituteType"),
                "sku": s.get("DigiKeyProductNumber"),
                "mpn": mpn,
                "manufacturer": key[1],
                "description": s.get("Description"),
                "unit_price": float(s["UnitPrice"]) if s.get("UnitPrice") not in (None, "") else None,
                "currency": self.currency,
                "stock": s.get("QuantityAvailable"),
                "url": self._site_url(s.get("ProductUrl")),
            })
        out.sort(key=lambda x: (x["substitute_type"] != "Direct", -(x["stock"] or 0)))
        return out
