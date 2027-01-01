"""InvenTree MCP server: lets Claude manage parts, stock, projects and distributor data."""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import re
from typing import Any, Literal
from urllib.parse import unquote, urlparse

import httpx

from . import parameters as part_parameters
from . import similarity
from .client import InvenTreeClient, InvenTreeError
from .config import Settings, protected_paths
from .distributors import Distributor, DistributorError, DistributorPart, build_distributors
from .errors import ExplainingMCPServer, explain
from .uploads import check_file_name, check_upload_path, guess_content_type, same_file_name

INSTRUCTIONS = """\
Tools for an InvenTree inventory of electronic parts and hobby/maker projects.

Concepts:
- Part: a component definition (e.g. "100nF 0603 X7R capacitor"). Stock items hold actual quantities at locations.
- Supplier part: a part as sold by a distributor (SKU, link, availability, price breaks).
- Manufacturer part: manufacturer + MPN for a part.
- Project: modelled as an *assembly* part in the projects category; its BOM lists the parts it needs.

Good workflows:
- Before creating a part, use search_parts / find_similar_parts to avoid duplicates and reuse stock.
- To add a part from Mouser/DigiKey/LCSC/Pollin use import_part_from_distributor: it creates the part with
  description, picture, datasheet, parameters, manufacturer part, supplier part and price breaks.
- For distributors without an API connector, research the data yourself and use create_part,
  set_part_image, add_supplier_part and set_part_parameters.
- refresh_supplier_parts updates prices and availability from the distributor APIs.
- To find parts with given properties at distributors use search_distributor_by_parameters
  (DigiKey filters natively; list_distributor_filters shows parameter names/values).
- find_distributor_alternatives finds substitutes/similar parts at distributors; combine it with
  find_similar_parts (own stock) when the user wants to reuse what they have.
- project_status shows what a project needs, what is missing, and what buying the rest costs.
- Parameters: look names up with list_parameter_templates and reuse them; list_part_parameters shows for many
  parts at once what is set and what is missing; set_part_parameters takes many parts at once.
- add_related_part links two parts that belong together, e.g. a PCB and the finished product.
- set_bom sets the BOM of any part, e.g. a kit; add_parts_to_project does so for projects.
- Attachments: files on this machine (KiCad footprints, STEP models...) go through upload_attachment;
  links and files on the internet through add_attachment. list_attachments shows what is attached.
  Neither adds a file whose name is already attached unless replace=true.
"""

mcp = ExplainingMCPServer("inventree", instructions=INSTRUCTIONS)
logging.getLogger("httpx").setLevel(logging.WARNING)

_settings: Settings | None = None
_client: InvenTreeClient | None = None
_distributors: dict[str, Distributor] | None = None

PROJECT_CATEGORY = os.environ.get("INVENTREE_PROJECT_CATEGORY", "Projects")


def settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings.from_env()
    return _settings


def api() -> InvenTreeClient:
    global _client
    if _client is None:
        _client = InvenTreeClient(settings())
    return _client


def distributors() -> dict[str, Distributor]:
    global _distributors
    if _distributors is None:
        _distributors = build_distributors(settings())
    return _distributors


def get_distributor(name: str) -> Distributor:
    d = distributors().get(name.strip().lower().replace("-", "").replace(" ", ""))
    if not d:
        raise ValueError(f"Unknown distributor '{name}'. Known: {', '.join(x.name for x in distributors().values())}")
    if not d.configured:
        raise ValueError(f"Distributor {d.name} is not configured - see README for the required API credentials")
    return d


# --------------------------------------------------------------------------- helpers

def _abs_url(url: str | None) -> str | None:
    if url and url.startswith("/"):
        return settings().inventree_url + url
    return url


def _web_url(kind: str, pk: int) -> str:
    return f"{settings().inventree_url}/web/{kind}/{pk}"


def _part_summary(p: dict[str, Any]) -> dict[str, Any]:
    out = {
        "id": p.get("pk"),
        "name": p.get("name"),
        "IPN": p.get("IPN") or None,
        "description": p.get("description"),
        "category": p.get("category_name") or (p.get("category_detail") or {}).get("pathstring") or p.get("category"),
        "in_stock": p.get("in_stock", p.get("total_in_stock")),
        "available": p.get("unallocated_stock"),
        "units": p.get("units") or None,
        "assembly": p.get("assembly"),
        "active": p.get("active"),
        "url": _web_url("part", p["pk"]) if p.get("pk") else None,
    }
    if p.get("keywords"):
        out["keywords"] = p["keywords"]
    if p.get("link"):
        out["link"] = p["link"]
    if p.get("image"):
        out["image"] = _abs_url(p["image"])
    return {k: v for k, v in out.items() if v is not None}


MAX_AVAILABLE = 9_999_999  # InvenTree stores supplier availability with at most 7 integer digits


def _cap_available(value: float | None) -> float | None:
    return None if value is None else min(float(value), MAX_AVAILABLE)


def _clip(text: str | None, n: int = 250) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


async def _find_by_name(path: str, name: str, key: str = "name", **filters: Any) -> dict | None:
    results, _ = await api().list(path, limit=100, search=name, **filters)
    for r in results:
        if str(r.get(key, "")).strip().lower() == name.strip().lower():
            return r
    return None


async def _ensure_tree_path(path: str, endpoint: str, description: str | None = None) -> dict:
    """Create 'A/B/C' style category or location paths as needed and return the leaf."""
    parent = None
    node: dict | None = None
    parts = [x.strip() for x in path.replace("\\", "/").split("/") if x.strip()]
    if not parts:
        raise ValueError("Empty path")
    for i, name in enumerate(parts):
        candidates, _ = await api().list(endpoint, limit=200, search=name, parent=parent if parent else None)
        node = next(
            (c for c in candidates if c["name"].lower() == name.lower() and c.get("parent") == parent),
            None,
        )
        if node is None:
            payload: dict[str, Any] = {"name": name, "parent": parent}
            if description and i == len(parts) - 1:
                payload["description"] = description
            node = await api().post(endpoint, payload)
        parent = node["pk"]
    assert node is not None
    return node


async def _resolve_category(category: int | str | None) -> int | None:
    if category in (None, ""):
        return None
    if isinstance(category, int) or str(category).isdigit():
        return int(category)
    return (await _ensure_tree_path(str(category), "part/category/"))["pk"]


async def _find_category(category: int | str) -> int:
    """Like _resolve_category, for tools that only read: creates nothing."""
    if isinstance(category, int) or category.strip().isdigit():
        return int(category)
    path = "/".join(x.strip() for x in category.replace("\\", "/").split("/") if x.strip())
    if path:
        rows = await api().list_all("part/category/", search=path.split("/")[-1])
        for key in ("pathstring", "name"):
            hits = [r["pk"] for r in rows if str(r.get(key, "")).casefold() == path.casefold()]
            if len(hits) == 1:
                return hits[0]
            if hits:
                raise ValueError(f"Several categories are called '{category}'; give the full path or the id")
    raise ValueError(f"Category '{category}' not found")


async def _resolve_location(location: int | str | None) -> int | None:
    if location in (None, ""):
        return None
    if isinstance(location, int) or str(location).isdigit():
        return int(location)
    return (await _ensure_tree_path(str(location), "stock/location/"))["pk"]


async def _ensure_company(
    name: str,
    *,
    supplier: bool = False,
    manufacturer: bool = False,
    website: str | None = None,
    description: str | None = None,
    currency: str | None = None,
) -> dict:
    existing = await _find_by_name("company/", name)
    if existing:
        updates: dict[str, Any] = {}
        if supplier and not existing.get("is_supplier"):
            updates["is_supplier"] = True
        if manufacturer and not existing.get("is_manufacturer"):
            updates["is_manufacturer"] = True
        if website and not existing.get("website"):
            updates["website"] = website
        if description and not existing.get("description"):
            updates["description"] = _clip(description)
        if updates:
            existing = await api().patch(f"company/{existing['pk']}/", updates)
        return existing
    payload: dict[str, Any] = {
        "name": name,
        "is_supplier": supplier,
        "is_manufacturer": manufacturer,
        "is_customer": False,
        "description": _clip(description),
        "website": website or "",
    }
    if currency:
        payload["currency"] = currency
    return await api().post("company/", payload)


async def _get_parameters(model_type: str, model_id: int) -> list[dict]:
    return await part_parameters.read(api(), model_id, model_type)


_param_dict = part_parameters.as_dict


async def _replace_price_breaks(supplier_part_id: int, breaks: list[tuple[float, float]], currency: str) -> None:
    old = await api().list_all("company/price-break/", part=supplier_part_id)
    for pb in old:
        await api().delete(f"company/price-break/{pb['pk']}/")
    for qty, price in sorted(breaks):
        await api().post(
            "company/price-break/",
            {"part": supplier_part_id, "quantity": qty, "price": f"{price:.6f}", "price_currency": currency},
        )


async def _supplier_parts(part_id: int) -> list[dict]:
    sps = await api().list_all("company/part/", part=part_id, supplier_detail=True, max_items=100)
    out = []
    for sp in sps:
        breaks = await api().list_all("company/price-break/", part=sp["pk"], max_items=50)
        out.append({
            "id": sp["pk"],
            "supplier": (sp.get("supplier_detail") or {}).get("name"),
            "SKU": sp.get("SKU"),
            "MPN": sp.get("MPN"),
            "link": sp.get("link") or None,
            "packaging": sp.get("packaging") or None,
            "pack_quantity": float(sp.get("pack_quantity_native") or 1),
            # never set (e.g. Pollin publishes no stock count) -> unknown, not 0
            "available": sp.get("available") if sp.get("availability_updated") else None,
            "availability_updated": sp.get("availability_updated"),
            "price_breaks": [
                {"quantity": pb["quantity"], "price": float(pb["price"]), "currency": pb.get("price_currency")}
                for pb in sorted(breaks, key=lambda b: b["quantity"])
            ],
        })
    return out


def _unit_price_at(price_breaks: list[dict], qty: float) -> tuple[float, str] | None:
    applicable = [pb for pb in price_breaks if pb["quantity"] <= max(qty, 1)]
    if not applicable:
        applicable = price_breaks[:1]  # MOQ above qty: you'd have to buy the first break
    if not applicable:
        return None
    best = max(applicable, key=lambda pb: pb["quantity"])
    return best["price"], best["currency"]


def _part_text(p: dict) -> str:
    return " ".join(str(p.get(k) or "") for k in ("name", "description", "keywords", "IPN"))


# --------------------------------------------------------------------------- overview & search

@mcp.tool()
async def inventory_overview() -> dict:
    """Summary of the inventory: counts, top-level categories, locations, and parts below minimum stock."""
    parts, n_parts = await api().list("part/", limit=1)
    _, n_items = await api().list("stock/", limit=1, in_stock=True)
    categories = await api().list_all("part/category/", max_items=500)
    locations = await api().list_all("stock/location/", max_items=500)
    low, n_low = await api().list("part/", limit=25, low_stock=True, active=True)
    _, n_no_stock = await api().list("part/", limit=1, has_stock=False, active=True, assembly=False)
    projects = await _project_category_id(create=False)
    _, n_projects = await api().list("part/", limit=1, category=projects, assembly=True) if projects else ([], 0)
    return {
        "inventree": settings().inventree_url,
        "parts": n_parts,
        "stock_items_in_stock": n_items,
        "parts_without_stock": n_no_stock,
        "projects": n_projects,
        "categories": [
            {"id": c["pk"], "path": c.get("pathstring"), "parts": c.get("part_count")} for c in categories
        ],
        "locations": [{"id": loc["pk"], "path": loc.get("pathstring"), "items": loc.get("items")} for loc in locations],
        "low_stock_count": n_low,
        "low_stock": [
            {**_part_summary(p), "minimum_stock": p.get("minimum_stock")} for p in low
        ],
        "distributors": {d.name: d.configured for d in distributors().values()},
    }


@mcp.tool()
async def search_parts(
    query: str | None = None,
    category: int | str | None = None,
    in_stock_only: bool = False,
    include_subcategories: bool = True,
    assembly: bool | None = None,
    active: bool | None = True,
    limit: int = 25,
    offset: int = 0,
) -> dict:
    """Search parts by text (name, description, keywords, IPN, MPN/SKU) and/or category.

    category: category id or path like "Electronics/Passives". in_stock_only: only parts with stock.
    """
    cat_id = None
    if category not in (None, ""):
        if isinstance(category, int) or str(category).isdigit():
            cat_id = int(category)
        else:
            found = await _find_by_name("part/category/", str(category).split("/")[-1])
            if not found:
                return {"count": 0, "results": [], "note": f"Category '{category}' not found"}
            cat_id = found["pk"]
    results, count = await api().list(
        "part/",
        limit=limit,
        offset=offset,
        search=query or None,
        category=cat_id,
        cascade=include_subcategories if cat_id else None,
        has_stock=True if in_stock_only else None,
        assembly=assembly,
        active=active,
    )
    return {"count": count, "results": [_part_summary(p) for p in results]}


@mcp.tool()
async def get_part(part_id: int) -> dict:
    """Full details of a part: description, stock per location, parameters, supplier parts with prices
    and availability, manufacturer parts, attachments (datasheets) and which projects/assemblies use it."""
    p = await api().get(f"part/{part_id}/", category_detail=True)
    stock = await api().list_all("stock/", part=part_id, in_stock=True, location_detail=True, max_items=200)
    params = await _get_parameters("part.part", part_id)
    mps = await api().list_all("company/part/manufacturer/", part=part_id, manufacturer_detail=True)
    attachments = await api().list_all("attachment/", model_type="part", model_id=part_id)
    used_in = await api().list_all("bom/", uses=part_id, part_detail=True, max_items=100)
    info = _part_summary(p)
    info.update({
        "category_path": (p.get("category_detail") or {}).get("pathstring"),
        "minimum_stock": p.get("minimum_stock"),
        "allocated": (p.get("allocated_to_build_orders") or 0) + (p.get("allocated_to_sales_orders") or 0),
        "on_order": p.get("ordering"),
        "pricing_range": [p.get("pricing_min"), p.get("pricing_max")],
        "stock": [
            {
                "stock_item_id": s["pk"],
                "quantity": s["quantity"],
                "location": (s.get("location_detail") or {}).get("pathstring"),
                "batch": s.get("batch") or None,
                "status": s.get("status_text"),
            }
            for s in stock
        ],
        "parameters": _param_dict(params),
        "manufacturer_parts": [
            {"id": m["pk"], "manufacturer": (m.get("manufacturer_detail") or {}).get("name"), "MPN": m.get("MPN")}
            for m in mps
        ],
        "supplier_parts": await _supplier_parts(part_id),
        "attachments": [
            {"id": a["pk"], "comment": a.get("comment"), "link": a.get("link") or _abs_url(a.get("attachment"))}
            for a in attachments
        ],
        "used_in": [
            {"assembly_id": b["part"], "assembly": (b.get("part_detail") or {}).get("name"), "quantity": b["quantity"]}
            for b in used_in
        ],
        "related_parts": [_related_summary(r, part_id) for r in await _related(part_id)],
    })
    return info


async def _related(part_id: int) -> list[dict]:
    return await api().list_all("part/related/", part=part_id, max_items=500)


def _related_summary(r: dict[str, Any], part_id: int) -> dict[str, Any]:
    """The other part of the relation, which InvenTree stores in either order."""
    other = "part_2" if r["part_1"] == part_id else "part_1"
    return {"part_id": r[other], "part": (r.get(f"{other}_detail") or {}).get("name"), "note": r.get("note") or None}


@mcp.tool()
async def add_related_part(part_id: int, related_part_id: int, note: str | None = None) -> dict:
    """Mark two parts as related, e.g. a PCB and the finished product, or a connector and its counterpart. It
    applies to both parts, so the order does not matter. note says how they are related. If they are related
    already, only the note is updated. Use set_bom instead when one part is built from the other.
    get_part shows the related parts."""
    if part_id == related_part_id:
        raise ValueError("A part cannot be related to itself")
    if note and len(note) > 500:
        raise ValueError("note is longer than 500 characters")
    status = "unchanged"
    relation = next((r for r in await _related(part_id) if related_part_id in (r["part_1"], r["part_2"])), None)
    if relation is None:
        relation = await api().post(
            "part/related/", {"part_1": part_id, "part_2": related_part_id, "note": note or ""}
        )
        status = "added"
    elif note is not None and note != (relation.get("note") or ""):
        relation = await api().patch(f"part/related/{relation['pk']}/", {"note": note})
        status = "note updated"
    return {"part_id": part_id, "status": status, "related": _related_summary(relation, part_id)}


@mcp.tool()
async def find_similar_parts(
    part_id: int | None = None,
    query: str | None = None,
    in_stock_only: bool = False,
    same_category_only: bool = False,
    limit: int = 10,
) -> dict:
    """Find parts in the inventory that are similar to an existing part or to a free-text description
    (e.g. "10k resistor 0603" or "3.3V LDO regulator SOT-23"). Uses value-aware matching
    (100nF == 0.1uF, 4k7 == 4.7kOhm), package names, categories and part parameters.
    Results include stock on hand and what the linked distributors have available.
    Use this before buying/creating parts to reuse what is already in stock."""
    return await _find_similar(part_id, query, in_stock_only, same_category_only, limit)


async def _find_similar(
    part_id: int | None,
    query: str | None,
    in_stock_only: bool,
    same_category_only: bool,
    limit: int,
) -> dict:
    if part_id is None and not query:
        raise ValueError("Give part_id or query")
    ref_params: dict[str, str] = {}
    ref_category = None
    text = query or ""
    if part_id is not None:
        ref = await api().get(f"part/{part_id}/")
        text = f"{_part_text(ref)} {query or ''}"
        ref_category = ref.get("category")
        ref_params = _param_dict(await _get_parameters("part.part", part_id))
        text += " " + " ".join(f"{v}" for v in ref_params.values())
    ref_tokens = similarity.tokenize(text)
    if not ref_tokens:
        raise ValueError("Nothing to compare - the reference has no usable text")

    candidates: dict[int, dict] = {}
    searches = [
        api().list("part/", limit=60, search=term, active=True, has_stock=True if in_stock_only else None)
        for term in similarity.search_terms(ref_tokens, 6)
    ]
    if ref_category:
        searches.append(api().list(
            "part/", limit=300, category=ref_category, active=True, has_stock=True if in_stock_only else None
        ))
    for results, _ in await asyncio.gather(*searches):
        for p in results:
            candidates[p["pk"]] = p
    candidates.pop(part_id or -1, None)
    if same_category_only and ref_category:
        candidates = {k: v for k, v in candidates.items() if v.get("category") == ref_category}

    scored = []
    for p in candidates.values():
        cand_tokens = similarity.tokenize(_part_text(p))
        s, common = similarity.score(ref_tokens, cand_tokens)
        if ref_category and p.get("category") == ref_category:
            s += 0.1
        if s > 0.05:
            scored.append([s, common, p])
    scored.sort(key=lambda x: -x[0])
    top = scored[: max(limit * 3, 15)]

    if ref_params:  # refine top candidates using parametric data
        cand_params = await asyncio.gather(*(_get_parameters("part.part", x[2]["pk"]) for x in top))
        for entry, params in zip(top, cand_params):
            ps, matched = similarity.parameter_score(ref_params, _param_dict(params))
            if matched:
                entry[0] = 0.6 * entry[0] + 0.4 * ps
                entry[1] = entry[1] + [f"param:{m}" for m in matched]
        top.sort(key=lambda x: -x[0])

    top = top[:limit]
    supplier_info = await asyncio.gather(
        *(api().list_all("company/part/", part=x[2]["pk"], supplier_detail=True, max_items=20) for x in top)
    )
    results = []
    for (s, common, p), sps in zip(top, supplier_info):
        r = _part_summary(p)
        r["similarity"] = round(min(s, 1.0), 3)
        r["matched_on"] = common[:8]
        r["distributor_availability"] = [
            {
                "supplier": (sp.get("supplier_detail") or {}).get("name"),
                "SKU": sp.get("SKU"),
                "available": sp.get("available"),
                "updated": sp.get("availability_updated"),
            }
            for sp in sps
        ]
        results.append(r)
    return {
        "reference": {"part_id": part_id, "query": query, "tokens": sorted(ref_tokens)[:30]},
        "candidates_considered": len(candidates),
        "results": results,
    }


# --------------------------------------------------------------------------- categories & locations

@mcp.tool()
async def list_categories(parent_id: int | None = None, search: str | None = None) -> list[dict]:
    """List part categories (optionally children of parent_id, or matching search)."""
    cats = await api().list_all("part/category/", parent=parent_id, search=search, max_items=1000)
    return [
        {"id": c["pk"], "name": c["name"], "path": c.get("pathstring"), "parent": c.get("parent"),
         "parts": c.get("part_count"), "description": c.get("description") or None}
        for c in cats
    ]


@mcp.tool()
async def create_category(path: str, description: str | None = None) -> dict:
    """Create a part category. path may be nested ("Electronics/Passives/Resistors"); missing levels are created."""
    c = await _ensure_tree_path(path, "part/category/", description)
    return {"id": c["pk"], "path": c.get("pathstring")}


@mcp.tool()
async def list_locations(search: str | None = None) -> list[dict]:
    """List stock locations (shelves, boxes, drawers...)."""
    locs = await api().list_all("stock/location/", search=search, max_items=1000)
    return [
        {"id": loc["pk"], "name": loc["name"], "path": loc.get("pathstring"), "items": loc.get("items"),
         "description": loc.get("description") or None}
        for loc in locs
    ]


@mcp.tool()
async def create_location(path: str, description: str | None = None) -> dict:
    """Create a stock location. path may be nested ("Workshop/Shelf A/Box 3"); missing levels are created."""
    loc = await _ensure_tree_path(path, "stock/location/", description)
    return {"id": loc["pk"], "path": loc.get("pathstring")}


# --------------------------------------------------------------------------- parts

@mcp.tool()
async def create_part(
    name: str,
    description: str,
    category: int | str | None = None,
    ipn: str | None = None,
    keywords: str | None = None,
    link: str | None = None,
    units: str | None = None,
    image_url: str | None = None,
    datasheet_url: str | None = None,
    parameters: dict[str, str] | None = None,
    minimum_stock: float | None = None,
    component: bool = True,
    purchaseable: bool = True,
    assembly: bool = False,
    initial_stock: float | None = None,
    location: int | str | None = None,
) -> dict:
    """Create a part. category / location accept an id or a path (created if missing).
    image_url: picture downloaded and attached. datasheet_url: added as link attachment.
    parameters: e.g. {"Resistance": "10k", "Package": "0603", "Tolerance": "1%"}.
    initial_stock + location: create a stock item right away."""
    payload: dict[str, Any] = {
        "name": name,
        "description": _clip(description),
        "category": await _resolve_category(category),
        "IPN": ipn or "",
        "keywords": keywords or "",
        "link": link or "",
        "units": units or "",
        "component": component,
        "purchaseable": purchaseable,
        "assembly": assembly,
        "active": True,
    }
    if minimum_stock is not None:
        payload["minimum_stock"] = minimum_stock
    part = await api().post("part/", payload)
    warnings = await _enrich_part(part["pk"], image_url, datasheet_url, parameters)
    result: dict[str, Any] = {"part": _part_summary(part)}
    if initial_stock:
        item = await api().post("stock/", {
            "part": part["pk"], "quantity": initial_stock, "location": await _resolve_location(location),
        })
        result["stock_item_id"] = (item[0] if isinstance(item, list) else item)["pk"]
    if warnings:
        result["warnings"] = warnings
    return result


async def _enrich_part(
    part_id: int,
    image_url: str | None,
    datasheet_url: str | None,
    parameters: dict[str, str] | None,
    replace_image: bool = True,
) -> list[str]:
    warnings = []
    if image_url:
        try:
            if replace_image or not (await api().get(f"part/{part_id}/")).get("image"):
                await api().upload_image(f"part/{part_id}/", image_url)
        except Exception as e:  # noqa: BLE001 - a missing picture should not fail the whole operation
            warnings.append(f"image not added: {e}")
    if datasheet_url:
        try:
            await _add_link_attachment("part", part_id, datasheet_url, "Datasheet")
        except Exception as e:  # noqa: BLE001
            warnings.append(f"datasheet not added: {e}")
    if parameters:
        try:
            templates = await part_parameters.Templates.load(api())
            done = await part_parameters.write(api(), templates, part_id, parameters)
            warnings += [f"parameter {name} not set: {why}" for name, why in done.get("failed", {}).items()]
        except Exception as e:  # noqa: BLE001
            warnings.append(f"parameters not fully set: {e}")
    return warnings


async def _add_link_attachment(model_type: str, model_id: int, link: str, comment: str) -> dict | None:
    existing = await api().list_all("attachment/", model_type=model_type, model_id=model_id)
    if any(a.get("link") == link for a in existing):
        return None
    return await api().post(
        "attachment/", {"model_type": model_type, "model_id": model_id, "link": link, "comment": comment}
    )


@mcp.tool()
async def update_part(
    part_id: int,
    name: str | None = None,
    description: str | None = None,
    category: int | str | None = None,
    ipn: str | None = None,
    keywords: str | None = None,
    link: str | None = None,
    units: str | None = None,
    minimum_stock: float | None = None,
    active: bool | None = None,
    image_url: str | None = None,
    datasheet_url: str | None = None,
    parameters: dict[str, str] | None = None,
) -> dict:
    """Edit a part. Only given fields change. Set active=false to retire a part.
    image_url replaces the picture; datasheet_url adds a link; parameters are merged/updated."""
    payload = {
        k: v for k, v in {
            "name": name,
            "description": _clip(description) if description is not None else None,
            "IPN": ipn,
            "keywords": keywords,
            "link": link,
            "units": units,
            "minimum_stock": minimum_stock,
            "active": active,
        }.items() if v is not None
    }
    if category is not None:
        payload["category"] = await _resolve_category(category)
    part = await api().patch(f"part/{part_id}/", payload) if payload else await api().get(f"part/{part_id}/")
    warnings = await _enrich_part(part_id, image_url, datasheet_url, parameters)
    if image_url:
        part = await api().get(f"part/{part_id}/")
    result: dict[str, Any] = {"part": _part_summary(part)}
    if warnings:
        result["warnings"] = warnings
    return result


@mcp.tool()
async def set_part_image(part_id: int, image_url: str) -> dict:
    """Download a picture from image_url and set it as the part's image. Do not guess image URLs: if you
    only know the product's web page, give that, and the answer lists the pictures on it to choose from."""
    part = await api().upload_image(f"part/{part_id}/", image_url)
    return {"part_id": part_id, "image": _abs_url(part.get("image"))}


MAX_PARTS = 100


@mcp.tool()
async def set_part_parameters(
    part_id: int | None = None,
    parameters: dict[str, str] | None = None,
    parts: list[dict[str, Any]] | None = None,
    create_missing_templates: bool = True,
) -> dict:
    """Set parametric data, e.g. {"Capacitance": "100nF", "Voltage": "50V", "Package": "0603"}. Existing values
    are overwritten. For one part give part_id and parameters, for several give
    parts: [{"part_id": 12, "parameters": {"Capacitance": "100nF"}}, ...] (at most 100).
    Names are those of parameter templates; look them up with list_parameter_templates to avoid
    near-duplicates. A missing template is created if the user may do that (staff only). A value that
    cannot be set is listed under "failed" with the reason; the others are stored all the same."""
    if parts and (part_id is not None or parameters):
        raise ValueError("Give either part_id and parameters, or parts")
    jobs = parts or [{"part_id": part_id, "parameters": parameters}]
    if len(jobs) > MAX_PARTS:
        raise ValueError(f"At most {MAX_PARTS} parts in one call")
    for job in jobs:
        if not isinstance(job.get("part_id"), int) or not isinstance(job.get("parameters"), dict):
            raise ValueError('Every part needs a part_id (number) and parameters ({"name": "value"})')
    templates = await part_parameters.Templates.load(api())
    results = []
    for job in jobs:
        entry: dict[str, Any] = {"part_id": job["part_id"]}
        try:
            entry["part"] = (await api().get(f"part/{job['part_id']}/")).get("name")
            entry |= await part_parameters.write(
                api(), templates, job["part_id"], job["parameters"], create_missing_templates
            )
            if not parts:
                entry["parameters"] = _param_dict(await _get_parameters("part.part", job["part_id"]))
        except (InvenTreeError, httpx.HTTPError) as exc:
            if not parts:
                raise
            entry["error"] = explain(exc)
        results.append(entry)
    if not parts:
        return results[0]
    return {
        "parts": results,
        "parts_with_problems": [r["part_id"] for r in results if r.get("failed") or r.get("error")],
    }


@mcp.tool()
async def list_part_parameters(
    part_ids: list[int] | None = None,
    category: int | str | None = None,
    names: list[str] | None = None,
    only_incomplete: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """Read the parameters of several parts at once: those in part_ids, or all in a category (id or path, with
    subcategories). Page with limit (at most 100) and offset. With names only these parameters are shown and
    every part lists the "missing" ones; only_incomplete=true then leaves out parts that have them all."""
    if (part_ids is None) == (category is None):
        raise ValueError("Give either part_ids or category")
    if only_incomplete and not names:
        raise ValueError("only_incomplete needs names: the parameters every part should have")
    limit, offset = max(1, min(limit, MAX_PARTS)), max(0, offset)
    titles: dict[int, str | None] = {}
    if part_ids is not None:
        ids = list(dict.fromkeys(part_ids))
        total = len(ids)
        ids = ids[offset:offset + limit]
    else:
        rows, total = await api().list(
            "part/", limit=limit, offset=offset, category=await _find_category(category), cascade=True, ordering="name"
        )
        ids = [r["pk"] for r in rows]
        titles = {r["pk"]: r.get("name") for r in rows}
    gate = asyncio.Semaphore(5)

    async def read(part_id: int) -> dict[str, Any]:
        async with gate:
            try:
                name = titles[part_id] if part_id in titles else (await api().get(f"part/{part_id}/")).get("name")
                params = _param_dict(await _get_parameters("part.part", part_id))
            except (InvenTreeError, httpx.HTTPError) as exc:
                return {"part_id": part_id, "error": explain(exc)}
        entry: dict[str, Any] = {"part_id": part_id, "part": name, "parameters": params}
        if names:
            have = {k.strip().casefold(): k for k in params}
            shown = [have[n.strip().casefold()] for n in names if n.strip().casefold() in have]
            entry["parameters"] = {k: params[k] for k in shown}
            entry["missing"] = [n for n in names if n.strip().casefold() not in have]
        return entry

    found = await asyncio.gather(*(read(i) for i in ids))
    result: dict[str, Any] = {
        "parts_total": total,
        "checked": len(ids),
        "parts": [e for e in found if not only_incomplete or e.get("error") or e["missing"]],
    }
    if offset + len(ids) < total:
        result["next_offset"] = offset + len(ids)
    if names:
        templates = await part_parameters.Templates.load(api())
        unknown = {n: templates.similar(n) for n in names if templates.find(n) is None}
        if unknown:
            result["no_such_template_but_similar"] = unknown
    return result


@mcp.tool()
async def list_parameter_templates(search: str | None = None, limit: int = 50, offset: int = 0) -> dict:
    """Find parameter templates, the names set_part_parameters takes, e.g. search="Connectivity". Also finds
    other spellings ("power watts" finds "Power (Watts)"), best match first. Without search all by name."""
    templates = await part_parameters.Templates.load(api())
    rows = templates.rows
    if search:
        order = {name: i for i, name in enumerate(templates.similar(search, n=len(rows)))}
        rows = sorted((t for t in rows if t["name"] in order), key=lambda t: order[t["name"]])
    offset = max(0, offset)
    shown = ("units", "description", "choices", "checkbox")
    return {
        "count": len(rows),
        "templates": [
            {"id": t["pk"], "name": t["name"], **{k: t[k] for k in shown if t.get(k)},
             **({"only_for": t["model_type"]} if t.get("model_type") else {}),
             **({"disabled": True} if t.get("enabled") is False else {})}
            for t in rows[offset:offset + max(1, min(limit, 500))]
        ],
    }


@mcp.tool()
async def create_parameter_template(
    name: str, units: str = "", description: str = "", choices: list[str] | None = None, even_if_similar: bool = False
) -> dict:
    """Create a parameter template. Needs a staff user in InvenTree. Refuses a name that differs from an
    existing one only in spaces, punctuation or case, unless even_if_similar=true. With units InvenTree accepts
    only values it can convert to them, so leave them empty for text."""
    if not name.strip():
        raise ValueError("name is empty")
    templates = await part_parameters.Templates.load(api())
    existing = templates.find(name)
    if existing:
        return {"id": existing["pk"], "name": existing["name"], "created": False}
    alike = templates.same_but_for_spelling(name)
    if alike and not even_if_similar:
        raise ValueError(f"There is already {', '.join(alike)}; use it, or set even_if_similar=true")
    t = await templates.create(name, units, description, ",".join(choices or []))
    return {"id": t["pk"], "name": t["name"], "created": True}


AttachmentTarget = Literal["part", "company", "supplierpart", "manufacturerpart", "stockitem"]


def _stored_name(a: dict[str, Any]) -> str | None:
    """File name InvenTree stored for a file attachment; None for a link."""
    if a.get("filename"):
        return str(a["filename"]).replace("\\", "/").rsplit("/", 1)[-1]
    if a.get("attachment"):
        return unquote(urlparse(str(a["attachment"])).path.rsplit("/", 1)[-1]) or None
    return None


def _attachment_summary(a: dict[str, Any]) -> dict[str, Any]:
    return {
        "attachment_id": a.get("pk"),
        "name": _stored_name(a),
        "link": a.get("link") or _abs_url(a.get("attachment")),
        "comment": a.get("comment") or "",
        "size": a.get("file_size") or None,
        "uploaded": a.get("upload_date"),
    }


async def _attachments(target: str, target_id: int) -> list[dict]:
    return await api().list_all("attachment/", model_type=target, model_id=target_id)


@mcp.tool()
async def list_attachments(target: AttachmentTarget, target_id: int) -> list[dict]:
    """List the files and links attached to a part/company/etc. A link has no name; link is the
    URL of a link or of the stored file."""
    return [_attachment_summary(a) for a in await _attachments(target, target_id)]


def _file_result(a: dict[str, Any], replaced: bool, note: str | None = None) -> dict[str, Any]:
    out = {
        "attachment_id": a["pk"],
        "file": _abs_url(a.get("attachment")),
        "name": _stored_name(a),
        "size": a.get("file_size"),
        "replaced": replaced,
    }
    if note:
        out["note"] = note
    return out


async def _attach_file(
    target: str, target_id: int, name: str, content: bytes, content_type: str, comment: str, replace: bool
) -> dict[str, Any]:
    """Upload a file unless one with the same name is attached already; replace=true deletes
    the existing ones first."""
    existing = [a for a in await _attachments(target, target_id) if same_file_name(_stored_name(a), name)]
    if existing and not replace:
        return _file_result(existing[0], replaced=False, note="already attached")
    for a in existing:
        await api().delete(f"attachment/{a['pk']}/")
    a = await api().upload_attachment(target, target_id, name, content, content_type, comment)
    return _file_result(a, replaced=bool(existing))


@mcp.tool()
async def upload_attachment(
    target: AttachmentTarget,
    target_id: int,
    path: str,
    comment: str = "",
    name: str | None = None,
    replace: bool = False,
) -> dict:
    """Attach a file from this machine (e.g. a KiCad footprint or a STEP model) to a part/company/etc.
    path must be inside INVENTREE_MCP_UPLOAD_DIRS. An attachment with the same file name is kept,
    unless replace=true, which deletes it first."""
    s = settings()
    max_bytes = int(s.upload_max_mb * 1_000_000)
    protected_dirs, protected_files = protected_paths()
    file, _ = check_upload_path(path, s.upload_dirs, max_bytes, protected_dirs, protected_files)
    name = check_file_name(name) if name else file.name
    content = await asyncio.to_thread(file.read_bytes)
    if len(content) > max_bytes:  # the file grew after the check
        raise ValueError(f"{path}: over the limit of {s.upload_max_mb:g} MB (INVENTREE_MCP_UPLOAD_MAX_MB)")
    return await _attach_file(target, target_id, name, content, guess_content_type(name), comment, replace)


@mcp.tool()
async def add_attachment(
    target: AttachmentTarget,
    target_id: int,
    url: str,
    comment: str = "",
    download: bool = False,
    replace: bool = False,
) -> dict:
    """Attach a link (e.g. datasheet, app note, product page) to a part/company/etc.
    download=true stores a copy of the file in InvenTree instead of just the link; a file with the
    same name is kept, unless replace=true, which deletes it first. For files on this machine use
    upload_attachment."""
    if not download:
        a = await _add_link_attachment(target, target_id, url, comment)
        return {"attachment_id": a["pk"] if a else None, "note": None if a else "link already attached"}
    content, name, content_type = await api().download(url)
    return await _attach_file(target, target_id, name, content, content_type, comment, replace)


# --------------------------------------------------------------------------- stock

@mcp.tool()
async def list_stock(
    part_id: int | None = None, location: int | str | None = None, search: str | None = None, limit: int = 100
) -> dict:
    """List stock items, filtered by part, location (id or path, includes sublocations) or text."""
    loc_id = None
    if location not in (None, ""):
        if isinstance(location, int) or str(location).isdigit():
            loc_id = int(location)
        else:
            found = await _find_by_name("stock/location/", str(location).split("/")[-1])
            if not found:
                return {"count": 0, "results": [], "note": f"Location '{location}' not found"}
            loc_id = found["pk"]
    items, count = await api().list(
        "stock/", limit=limit, part=part_id, location=loc_id, cascade=True if loc_id else None,
        search=search, in_stock=True, part_detail=True, location_detail=True,
    )
    return {
        "count": count,
        "results": [
            {
                "stock_item_id": s["pk"],
                "part_id": s["part"],
                "part": (s.get("part_detail") or {}).get("full_name"),
                "quantity": s["quantity"],
                "location": (s.get("location_detail") or {}).get("pathstring"),
                "batch": s.get("batch") or None,
                "status": s.get("status_text"),
            }
            for s in items
        ],
    }


@mcp.tool()
async def add_stock(
    part_id: int,
    quantity: float,
    location: int | str | None = None,
    batch: str | None = None,
    purchase_price: float | None = None,
    currency: str | None = None,
    supplier_part_id: int | None = None,
) -> dict:
    """Add new stock of a part (e.g. after a delivery). location: id or path (created if missing)."""
    payload: dict[str, Any] = {
        "part": part_id,
        "quantity": quantity,
        "location": await _resolve_location(location),
        "batch": batch or "",
    }
    if supplier_part_id:
        payload["supplier_part"] = supplier_part_id
    if purchase_price is not None:
        payload["purchase_price"] = purchase_price
        if currency:
            payload["purchase_price_currency"] = currency
    item = await api().post("stock/", payload)
    item = item[0] if isinstance(item, list) else item
    return {"stock_item_id": item["pk"], "quantity": item["quantity"], "part_id": part_id}


@mcp.tool()
async def adjust_stock(
    stock_item_id: int,
    action: Literal["count", "add", "remove", "transfer"],
    quantity: float,
    location: int | str | None = None,
    notes: str = "",
) -> dict:
    """Adjust a stock item: count (set the actual quantity), add, remove (consume),
    or transfer quantity to another location (id or path)."""
    item: dict[str, Any] = {"pk": stock_item_id, "quantity": quantity}
    payload: dict[str, Any] = {"items": [item], "notes": notes}
    if action == "transfer":
        loc = await _resolve_location(location)
        if loc is None:
            raise ValueError("transfer needs a location")
        payload["location"] = loc
    await api().post(f"stock/{action}/", payload)
    s = await api().get(f"stock/{stock_item_id}/", location_detail=True)
    result = {
        "stock_item_id": stock_item_id,
        "quantity": s.get("quantity"),
        "location": (s.get("location_detail") or {}).get("pathstring"),
    }
    if action == "transfer" and s.get("location") != payload["location"]:
        # A partial transfer splits the item: the moved quantity becomes a new stock item
        result["note"] = f"{quantity:g} moved into a new stock item at location {payload['location']}"
    return result


# --------------------------------------------------------------------------- companies & supplier parts

@mcp.tool()
async def list_companies(
    search: str | None = None, role: Literal["supplier", "manufacturer", "customer", "any"] = "any"
) -> list[dict]:
    """List companies (distributors/suppliers, manufacturers)."""
    filters: dict[str, Any] = {}
    if role != "any":
        filters[f"is_{role}"] = True
    companies = await api().list_all("company/", search=search, max_items=500, **filters)
    return [
        {
            "id": c["pk"], "name": c["name"], "description": c.get("description") or None,
            "website": c.get("website") or None, "supplier": c.get("is_supplier"),
            "manufacturer": c.get("is_manufacturer"), "currency": c.get("currency"),
            "parts_supplied": c.get("parts_supplied"), "image": _abs_url(c.get("image")),
        }
        for c in companies
    ]


@mcp.tool()
async def upsert_company(
    name: str,
    description: str | None = None,
    website: str | None = None,
    is_supplier: bool | None = None,
    is_manufacturer: bool | None = None,
    currency: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    image_url: str | None = None,
) -> dict:
    """Create or update a company (distributor or manufacturer) by name: description, website,
    contact info, default currency, and a logo/picture downloaded from image_url."""
    existing = await _find_by_name("company/", name)
    payload = {
        k: v for k, v in {
            "name": name, "description": _clip(description) if description is not None else None,
            "website": website, "is_supplier": is_supplier, "is_manufacturer": is_manufacturer,
            "currency": currency, "email": email, "phone": phone,
        }.items() if v is not None
    }
    if existing:
        company = await api().patch(f"company/{existing['pk']}/", payload)
    else:
        payload.setdefault("is_supplier", False)
        payload.setdefault("is_manufacturer", False)
        payload.setdefault("is_customer", False)
        company = await api().post("company/", payload)
    result: dict[str, Any] = {"id": company["pk"], "name": company["name"], "created": not existing}
    if image_url:
        try:
            company = await api().upload_image(f"company/{company['pk']}/", image_url)
            result["image"] = _abs_url(company.get("image"))
        except Exception as e:  # noqa: BLE001
            result["warning"] = f"image not added: {e}"
    return result


@mcp.tool()
async def add_supplier_part(
    part_id: int,
    supplier: str,
    sku: str,
    link: str | None = None,
    description: str | None = None,
    available: float | None = None,
    price_breaks: list[dict[str, float]] | None = None,
    currency: str = "EUR",
    manufacturer: str | None = None,
    mpn: str | None = None,
    packaging: str | None = None,
    note: str | None = None,
) -> dict:
    """Link a part to a supplier offer manually (for shops without an API connector, e.g. Reichelt,
    Conrad, AliExpress, eBay). Creates/updates the supplier company, manufacturer part and the
    supplier part (matched by supplier + SKU). price_breaks: [{"quantity": 1, "price": 0.12}, {"quantity": 100, "price": 0.05}]."""
    sup = await _ensure_company(supplier, supplier=True)
    mp_id = None
    if manufacturer and mpn:
        mp_id = (await _ensure_manufacturer_part(part_id, manufacturer, mpn))["pk"]
    sp = await _upsert_supplier_part(part_id, sup["pk"], sku, {
        "link": link, "description": _clip(description) if description else None, "available": available,
        "manufacturer_part": mp_id, "packaging": packaging, "note": note,
    })
    if price_breaks:
        await _replace_price_breaks(sp["pk"], [(float(b["quantity"]), float(b["price"])) for b in price_breaks], currency)
    return {"supplier_part_id": sp["pk"], "supplier": supplier, "SKU": sku}


@mcp.tool()
async def set_price_breaks(supplier_part_id: int, price_breaks: list[dict[str, float]], currency: str = "EUR") -> dict:
    """Replace the price breaks of a supplier part: [{"quantity": 1, "price": 0.10}, {"quantity": 10, "price": 0.07}]."""
    await _replace_price_breaks(supplier_part_id, [(float(b["quantity"]), float(b["price"])) for b in price_breaks], currency)
    return {"supplier_part_id": supplier_part_id, "price_breaks": len(price_breaks), "currency": currency}


@mcp.tool()
async def update_availability(supplier_part_id: int, available: float) -> dict:
    """Record how many units a supplier currently has available (timestamp is updated by InvenTree)."""
    sp = await api().patch(f"company/part/{supplier_part_id}/", {"available": _cap_available(available)})
    return {"supplier_part_id": supplier_part_id, "available": sp.get("available"), "updated": sp.get("availability_updated")}


async def _ensure_manufacturer_part(part_id: int, manufacturer: str, mpn: str) -> dict:
    mfr = await _ensure_company(manufacturer, manufacturer=True)
    existing = await api().list_all("company/part/manufacturer/", part=part_id, manufacturer=mfr["pk"])
    for mp in existing:
        if (mp.get("MPN") or "").lower() == mpn.lower():
            return mp
    return await api().post("company/part/manufacturer/", {"part": part_id, "manufacturer": mfr["pk"], "MPN": mpn})


async def _upsert_supplier_part(part_id: int, supplier_id: int, sku: str, fields: dict[str, Any]) -> dict:
    fields = {k: v for k, v in fields.items() if v is not None}
    if "available" in fields:
        fields["available"] = _cap_available(fields["available"])
    existing = await api().list_all("company/part/", part=part_id, supplier=supplier_id)
    for sp in existing:
        if (sp.get("SKU") or "").lower() == sku.lower():
            return await api().patch(f"company/part/{sp['pk']}/", fields) if fields else sp
    return await api().post("company/part/", {"part": part_id, "supplier": supplier_id, "SKU": sku, **fields})


# --------------------------------------------------------------------------- distributors

@mcp.tool()
async def distributor_status() -> list[dict]:
    """Which distributor API connectors are configured."""
    return [
        {"name": d.name, "configured": d.configured, "website": d.website}
        for d in distributors().values()
    ]


@mcp.tool()
async def search_distributor(query: str, distributor: str = "all", limit: int = 5) -> dict:
    """Search distributors (Mouser, DigiKey, LCSC, Pollin, or "all" configured) by keyword or part number.
    Pollin: German keywords work best (e.g. "Hohlbuchse 2,1"); it publishes no stock counts, only availability text.
    Returns SKU, MPN, manufacturer, description, stock, price breaks, image/datasheet URLs and parameters."""
    targets = [d for d in distributors().values() if d.configured] if distributor == "all" else [get_distributor(distributor)]
    if not targets:
        raise ValueError("No distributor connector is configured - see README")

    async def run(d: Distributor) -> tuple[str, Any]:
        try:
            return d.name, [_compact_dp(x) for x in await d.search(query, limit)]
        except (DistributorError, Exception) as e:  # noqa: BLE001
            return d.name, {"error": str(e)}

    return dict(await asyncio.gather(*(run(d) for d in targets)))


def _compact_dp(dp: DistributorPart) -> dict:
    d = dp.to_dict()
    d["parameters"] = dict(list(dp.parameters.items())[:15])
    return {k: v for k, v in d.items() if v not in (None, [], {}, "")}


@mcp.tool()
async def lookup_distributor_part(distributor: str, sku: str) -> dict:
    """Get full live data for one distributor part number (SKU; for Mouser/DigiKey an MPN also works)."""
    dp = await get_distributor(distributor).lookup(sku)
    if not dp:
        return {"found": False}
    return {"found": True, **dp.to_dict()}


@mcp.tool()
async def import_part_from_distributor(
    distributor: str,
    sku: str,
    category: int | str | None = None,
    part_id: int | None = None,
    name: str | None = None,
    add_image: bool = True,
    add_datasheet: bool = True,
    add_parameters: bool = True,
    initial_stock: float | None = None,
    location: int | str | None = None,
) -> dict:
    """Create (or extend) an InvenTree part from a Mouser / DigiKey / LCSC / Pollin product
    (Pollin: article number like 452316 or the product URL):
    part with description, picture, datasheet link and parameters; manufacturer + MPN;
    supplier company (with description/website); supplier part with link, availability and price breaks.
    If part_id is given, or a part with the same manufacturer part number already exists,
    the distributor offer is added to that part instead of creating a duplicate.
    category: id or path (created if missing), e.g. "Electronics/Passives/Capacitors"."""
    dist = get_distributor(distributor)
    dp = await dist.lookup(sku)
    if not dp:
        return {"error": f"{dist.name} has no part '{sku}'"}
    warnings: list[str] = []

    supplier = await _ensure_company(dist.name, supplier=True, website=dist.website, description=dist.description)

    created = False
    if part_id is None and dp.mpn:
        matches = await api().list_all("company/part/manufacturer/", search=dp.mpn, part_detail=True)
        match = next((m for m in matches if (m.get("MPN") or "").lower() == dp.mpn.lower()), None)
        if match:
            part_id = match["part"]
    # Shops like Pollin rarely give an MPN: then the product title is a better name than the shop's SKU
    default_name = name or dp.mpn or _clip(dp.description, 100) or dp.sku
    if part_id is None:  # a part with the same name (often the MPN) may exist without manufacturer data
        wanted = (default_name).strip().lower()
        same_name, _ = await api().list("part/", limit=50, search=default_name)
        match = next((p for p in same_name if (p.get("name") or "").strip().lower() == wanted), None)
        if match:
            part_id = match["pk"]
    if part_id is None:
        part = await api().post("part/", {
            "name": default_name,
            "description": _clip(dp.description or f"{dp.manufacturer} {dp.mpn}"),
            "category": await _resolve_category(category),
            "keywords": _clip(" ".join(filter(None, [dp.manufacturer, dp.mpn, dp.category])), 250),
            "link": dp.url or "",
            "component": True,
            "purchaseable": True,
            "active": True,
        })
        part_id = part["pk"]
        created = True

    warnings += await _enrich_part(
        part_id,
        dp.image_url if add_image else None,
        dp.datasheet_url if add_datasheet else None,
        dp.parameters if add_parameters else None,
        replace_image=False,
    )

    mp_id = None
    if dp.manufacturer and dp.mpn:
        mp_id = (await _ensure_manufacturer_part(part_id, dp.manufacturer, dp.mpn))["pk"]

    note_bits = [
        f"MOQ {dp.min_order_qty}" if dp.min_order_qty else None,
        f"Lead time {dp.lead_time}" if dp.lead_time else None,
        f"Availability: {dp.availability}" if dp.availability else None,
    ]
    sp = await _upsert_supplier_part(part_id, supplier["pk"], dp.sku, {
        "link": dp.url,
        "description": _clip(dp.description),
        "available": dp.stock,
        "manufacturer_part": mp_id,
        "packaging": _clip(dp.packaging, 50) if dp.packaging else None,
        "pack_quantity": str(dp.pack_quantity) if dp.pack_quantity else None,
        "note": "; ".join(filter(None, note_bits)) or None,
    })
    if dp.price_breaks:
        await _replace_price_breaks(
            sp["pk"], [(pb.quantity, pb.price) for pb in dp.price_breaks], dp.price_breaks[0].currency
        )

    result: dict[str, Any] = {
        "part": _part_summary(await api().get(f"part/{part_id}/")),
        "created_new_part": created,
        "supplier_part_id": sp["pk"],
        "distributor": dist.name,
        "SKU": dp.sku,
        "MPN": dp.mpn,
        "manufacturer": dp.manufacturer,
        "available": dp.stock if dp.stock is not None else dp.availability,
        "pack_quantity": dp.pack_quantity,
        "price_breaks": [(pb.quantity, pb.price, pb.currency) for pb in dp.price_breaks],
    }
    if dp.pack_quantity:
        result["note"] = f"Prices are per pack of {dp.pack_quantity}"
    if initial_stock:
        item = await api().post("stock/", {
            "part": part_id, "quantity": initial_stock, "location": await _resolve_location(location),
            "supplier_part": sp["pk"],
        })
        result["stock_item_id"] = (item[0] if isinstance(item, list) else item)["pk"]
    if warnings:
        result["warnings"] = warnings
    return result


@mcp.tool()
async def refresh_supplier_parts(
    part_id: int | None = None,
    supplier_part_id: int | None = None,
    distributor: str | None = None,
    update_descriptions: bool = False,
    max_parts: int = 50,
) -> dict:
    """Pull current prices and availability from the distributor APIs into InvenTree supplier parts.
    Scope: one supplier part, all offers of one part, or (no ids) every supplier part of the
    API-connected distributors (optionally only one distributor), up to max_parts."""
    if supplier_part_id:
        sps = [await api().get(f"company/part/{supplier_part_id}/", supplier_detail=True)]
    else:
        sps = await api().list_all("company/part/", part=part_id, supplier_detail=True, max_items=2000)

    known = {d.name.lower(): d for d in distributors().values() if d.configured}
    todo = []
    for sp in sps:
        sup_name = ((sp.get("supplier_detail") or {}).get("name") or "").lower().replace("-", "").replace(" ", "")
        d = known.get(sup_name)
        if d and (not distributor or d.name.lower() == distributor.lower()):
            todo.append((sp, d))
    todo = todo[:max_parts]

    updated, failed = [], []
    sem = asyncio.Semaphore(4)

    async def refresh(sp: dict, d: Distributor) -> None:
        async with sem:
            try:
                dp = await d.lookup(sp["SKU"])
                if not dp:
                    failed.append({"supplier_part_id": sp["pk"], "SKU": sp["SKU"], "error": "not found at distributor"})
                    return
                fields: dict[str, Any] = {}
                if dp.stock is not None:  # some shops (Pollin) publish no stock count
                    fields["available"] = _cap_available(dp.stock)
                if dp.url:
                    fields["link"] = dp.url
                if update_descriptions and dp.description:
                    fields["description"] = _clip(dp.description)
                if fields:
                    await api().patch(f"company/part/{sp['pk']}/", fields)
                old_breaks = await api().list_all("company/price-break/", part=sp["pk"])
                old_p1 = min(old_breaks, key=lambda b: b["quantity"])["price"] if old_breaks else None
                if dp.price_breaks:
                    await _replace_price_breaks(
                        sp["pk"], [(pb.quantity, pb.price) for pb in dp.price_breaks], dp.price_breaks[0].currency
                    )
                new_p1 = dp.price_breaks[0] if dp.price_breaks else None
                updated.append({
                    "supplier_part_id": sp["pk"],
                    "part_id": sp["part"],
                    "distributor": d.name,
                    "SKU": sp["SKU"],
                    "available": {"old": sp.get("available"), "new": dp.stock if dp.stock is not None else dp.availability},
                    "unit_price": {
                        "old": float(old_p1) if old_p1 is not None else None,
                        "new": new_p1.price if new_p1 else None,
                        "currency": new_p1.currency if new_p1 else None,
                    },
                })
            except Exception as e:  # noqa: BLE001
                failed.append({"supplier_part_id": sp["pk"], "SKU": sp.get("SKU"), "error": str(e)})

    await asyncio.gather(*(refresh(sp, d) for sp, d in todo))
    skipped = len(sps) - len(todo)
    return {"updated": updated, "failed": failed, "skipped_no_connector_or_limit": skipped}


# --------------------------------------------------------------------------- distributor parametric search & alternatives

# Which parameters define what a part *is*, for "same parameters" searches. Ranked by tier:
# 0 = kind/main value, 1 = package/mechanics (must fit), 2 = electrical ratings, 3 = secondary properties.
# When too few products match, the search is relaxed by dropping parameters from the end.
_TIER0 = ("resistance", "capacitance", "inductance", "technology", "type", "voltage - output",
          "core processor", "configuration", "number of positions", "number of outputs")
_TIER1_WORDS = ("voltage", "current", "power", "frequency", "memory size")
_TIER2 = ("supplier device package", "package / case", "pitch", "gender", "number of rows", "actual diameter")
_TIER3 = ("tolerance", "temperature coefficient", "mounting type", "speed", "interface", "color",
          "internal switch", "number of circuits")
_NEVER = ("operating temperature", "size", "height", "features", "ratings", "grade", "qualification",
          "packaging", "failure rate", "number of terminations", "series", "part status", "base product",
          "dimension", "lead", "approval", "@")


def _key_parameters(params: dict[str, str]) -> list[str]:
    """Most defining parameters of a part (max 6), most important first."""
    ranked = []
    for name, value in params.items():
        n = name.lower()
        if any(x in n for x in _NEVER) or "@" in str(value) or str(value).strip() in ("-", ""):
            continue
        if any(x in n for x in _TIER3):  # checked first: 'mounting type' is not a 'type'
            tier = 3
        elif any(x in n for x in _TIER2):
            tier = 1
        elif any(x in n for x in _TIER0):
            tier = 0
        elif any(x in n for x in _TIER1_WORDS) and similarity.parse_quantity(value):
            tier = 2
        else:
            continue
        ranked.append((tier, name))
    ranked.sort()
    names = [n for _, n in ranked]
    if "Supplier Device Package" in names and "Package / Case" in names:
        names.remove("Package / Case")  # same information twice
    return names[:6]


def _brief(dp: DistributorPart, **extra: Any) -> dict:
    pb = dp.price_breaks[0] if dp.price_breaks else None
    out = {
        "distributor": dp.distributor,
        "sku": dp.sku,
        "mpn": dp.mpn,
        "manufacturer": dp.manufacturer,
        "description": dp.description,
        "stock": dp.stock if dp.stock is not None else dp.availability,
        "price_from": {"quantity": pb.quantity, "price": pb.price, "currency": pb.currency} if pb else None,
        "pack_quantity": dp.pack_quantity,
        "url": dp.url,
        **extra,
    }
    return {k: v for k, v in out.items() if v not in (None, "", [], {})}


def _in_stock(dp: DistributorPart) -> bool:
    if dp.stock is not None:
        return dp.stock > 0
    return "in stock" in (dp.availability or "").lower() or "limited" in (dp.availability or "").lower()


def _client_side_match(dp: DistributorPart, filters: dict[str, Any]) -> tuple[bool, list[str]]:
    """Check filters against a product's parameters, falling back to its description."""
    failed = []
    # keep German decimal commas ('5,5/2,1 mm'), split '5.5/2.1' into separate values
    desc = re.sub(r"(\d),(\d)", r"\1.\2", dp.description or "").replace("/", " / ")
    desc_tokens = [t for t in re.split(r"[\s;]+|,\s+", desc) if t and t != "/"]
    desc_chunks = desc_tokens + [" ".join(desc_tokens[i:i + 2]) for i in range(len(desc_tokens) - 1)]
    for wanted, spec in filters.items():
        specs = [str(x) for x in spec] if isinstance(spec, (list, tuple)) else [str(spec)]
        names = similarity.candidate_param_names(wanted, list(dp.parameters))
        values = [dp.parameters[n] for n in names] if names else desc_chunks
        ok = any(
            similarity.value_matches(sp, v) or similarity.value_contains(sp, v) for sp in specs for v in values
        )
        if not ok:
            failed.append(wanted)
    return not failed, failed


def _query_terms_from_filters(filters: dict[str, Any]) -> str:
    terms = []
    for spec in filters.values():
        for sp in spec if isinstance(spec, (list, tuple)) else [spec]:
            sp = str(sp)
            if not any(op in sp for op in (">", "<", "..", "|")):
                terms.append(sp)
    return " ".join(terms)


@mcp.tool()
async def search_distributor_by_parameters(
    filters: dict[str, Any],
    keywords: str = "",
    distributor: str = "digikey",
    category: str | int | None = None,
    in_stock_only: bool = True,
    sort: Literal["price", "stock", "relevance"] = "price",
    limit: int = 10,
) -> dict:
    """Find distributor products with specific properties (parametric search).

    filters: {parameter: spec}, e.g. {"resistance": "10k", "package": "0603", "tolerance": "<=1%"}
      or {"capacitance": "100nF", "voltage": ">=25V", "dielectric": "X7R", "package": "0603|0805"}.
      Spec forms: exact value, comparison (>=, <=, >, <), range ("1k..10k"), alternatives ("a|b").
      Names are matched loosely (package, voltage, current, power, tolerance, value, ...).
    keywords / category: what kind of part (e.g. "chip resistor", "LDO regulator", "ceramic capacitor");
      DigiKey picks the category from them. Use list_distributor_filters to see exact parameter names/values.
    distributor: "digikey" (native parametric filters), "mouser" or "pollin" (keyword search, then filtered
      locally - less complete), or "all".
    """
    names = [d.name.lower() for d in distributors().values() if d.configured and d.supports_keyword_search] \
        if distributor == "all" else [distributor]
    out: dict[str, Any] = {}
    for name in names:
        try:
            d = get_distributor(name)
            if d.supports_parametric:
                r = await d.parametric_search(keywords, filters, category, in_stock_only, sort, limit)  # type: ignore[attr-defined]
                out[d.name] = {**{k: v for k, v in r.items() if k != "results"},
                               "results": [_brief(x) for x in r["results"]]}
                continue
            if not d.supports_keyword_search:
                out[d.name] = {"error": f"{d.name} supports no keyword search (only part-number lookups)"}
                continue
            query = " ".join(filter(None, [keywords, str(category or ""), _query_terms_from_filters(filters)]))
            fetch = min(limit * 2, 10) if d.name == "Pollin" else min(max(limit * 4, 20), 50)
            found = await d.search(query, fetch)
            hits = []
            for dp in found:
                ok, _ = _client_side_match(dp, filters)
                if ok and (not in_stock_only or _in_stock(dp)):
                    hits.append(dp)
            kw_words = [w for w in re.split(r"\W+", keywords.lower()) if len(w) > 2]

            def kw_misses(x: DistributorPart) -> int:  # products that contain the keywords come first
                text = f"{x.description} {x.category} {' '.join(x.parameters.values())}".lower()
                return sum(w not in text for w in kw_words)

            if sort == "price":
                hits.sort(key=lambda x: (kw_misses(x),
                                         x.price_breaks[0].price / (x.pack_quantity or 1) if x.price_breaks else 1e9))
            elif sort == "stock":
                hits.sort(key=lambda x: (kw_misses(x), -(x.stock or 0)))
            else:
                hits.sort(key=kw_misses)
            out[d.name] = {
                "query": query,
                "checked": len(found),
                "note": "keyword search filtered locally - may miss matches",
                "results": [_brief(x) for x in hits[:limit]],
            }
        except Exception as e:  # noqa: BLE001
            out[name] = {"error": str(e)}
    return out


@mcp.tool()
async def list_distributor_filters(
    keywords: str = "",
    category: str | int | None = None,
    parameter: str | None = None,
    value_contains: str | None = None,
    distributor: str = "digikey",
) -> dict:
    """Show which parametric filters DigiKey offers for a kind of part, with the most common values.
    Give keywords or a category ("chip resistor", "aluminum electrolytic capacitor", 52).
    parameter: show all values of one parameter (optionally only those containing value_contains)."""
    d = get_distributor(distributor)
    if not d.supports_parametric:
        return {"error": f"{d.name} has no parametric filters; use search_distributor_by_parameters (local filtering)"}
    cat = await d.resolve_category(keywords, category)  # type: ignore[attr-defined]
    if not cat:
        return {"error": "Could not determine a category - give keywords or a category"}
    available, count = await d.filter_options(cat["id"])  # type: ignore[attr-defined]
    if parameter:
        names = similarity.candidate_param_names(parameter, [f.get("ParameterName", "") for f in available])
        if not names:
            return {"category": cat, "error": f"No parameter like '{parameter}'",
                    "parameters": [f.get("ParameterName") for f in available]}
        f = next(x for x in available if x.get("ParameterName") == names[0])
        values = [v for v in f.get("FilterValues") or []
                  if not value_contains or value_contains.lower() in (v.get("ValueName") or "").lower()]
        values.sort(key=lambda v: -(v.get("ProductCount") or 0))
        return {"category": cat, "parameter": names[0], "value_count": len(values),
                "values": [{"value": v["ValueName"], "products": v.get("ProductCount")} for v in values[:200]]}
    return {
        "category": cat,
        "products_in_category": count,
        "parameters": [
            {
                "name": f.get("ParameterName"),
                "value_count": len(f.get("FilterValues") or []),
                "common_values": [v["ValueName"] for v in sorted(
                    f.get("FilterValues") or [], key=lambda v: -(v.get("ProductCount") or 0))[:12]],
            }
            for f in available
        ],
    }


async def _reference_part(part_id: int | None, distributor: str | None, sku: str | None) -> tuple[DistributorPart, str]:
    """The part to find alternatives for, as distributor data where possible."""
    if distributor and sku:
        dp = await get_distributor(distributor).lookup(sku)
        if not dp:
            raise ValueError(f"{distributor} has no part '{sku}'")
        return dp, f"{dp.distributor} {dp.sku}"
    if part_id is None:
        raise ValueError("Give part_id, or distributor + sku")
    part = await api().get(f"part/{part_id}/", category_detail=True)
    known = {d.name.lower(): d for d in distributors().values() if d.configured}
    sps = await api().list_all("company/part/", part=part_id, supplier_detail=True, max_items=50)
    sps.sort(key=lambda sp: ((sp.get("supplier_detail") or {}).get("name", "").lower() != "digikey"))
    for sp in sps:
        d = known.get(((sp.get("supplier_detail") or {}).get("name") or "").lower())
        if d and sp.get("SKU"):
            try:
                dp = await d.lookup(sp["SKU"])
                if dp:
                    return dp, f"InvenTree part {part_id} via {d.name} {dp.sku}"
            except Exception:  # noqa: BLE001 - fall back to the InvenTree data
                pass
    mps = await api().list_all("company/part/manufacturer/", part=part_id, max_items=5)
    params = _param_dict(await _get_parameters("part.part", part_id))
    return DistributorPart(
        distributor="InvenTree",
        sku=str(part_id),
        mpn=(mps[0].get("MPN") if mps else None),
        description=f"{part.get('name')} {part.get('description') or ''}".strip(),
        category=(part.get("category_detail") or {}).get("name"),
        parameters={k: v for k, v in params.items() if v},
    ), f"InvenTree part {part_id}"


@mcp.tool()
async def find_distributor_alternatives(
    part_id: int | None = None,
    distributor: str | None = None,
    sku: str | None = None,
    search_in: str = "all",
    in_stock_only: bool = True,
    limit: int = 8,
) -> dict:
    """Find similar / substitute parts at distributors for a part from the inventory (part_id)
    or a distributor product (distributor + sku, e.g. "digikey", "4654-FC68148-ND").

    DigiKey: DigiKey's own substitute list (Direct = drop-in, Similar) plus a parametric search for
    products with the same key parameters (value, package, voltage, ...).
    Mouser / Pollin: keyword search ranked by value-aware similarity.
    Combine with find_similar_parts to also check what is already in stock."""
    ref, ref_label = await _reference_part(part_id, distributor, sku)
    targets = [d for d in distributors().values() if d.configured] if search_in == "all" \
        else [get_distributor(x) for x in search_in.split(",")]
    ref_tokens = similarity.tokenize(" ".join(filter(None, [ref.description, ref.mpn, ref.category, *ref.parameters.values()])))
    result: dict[str, Any] = {"reference": _brief(ref, category=ref.category, parameters=dict(list(ref.parameters.items())[:12])),
                              "reference_source": ref_label}

    for d in targets:
        try:
            if d.supports_parametric:
                result[d.name] = await _digikey_alternatives(d, ref, in_stock_only, limit)
            elif not d.supports_keyword_search:
                result[d.name] = {"note": f"{d.name} supports only part-number lookups - no similarity search"}
            else:
                values = [v for k, v in ref.parameters.items()
                          if similarity.parse_quantity(v) or any(x in k.lower() for x in ("package", "case", "gehäuse"))]
                kind = (ref.category or (ref.description or "").split(",")[0]).split(" - ")[0]
                query = " ".join([kind, *values[:3]]).strip() or (ref.description or "")
                found = await d.search(query, min(limit * 2, 10) if d.name == "Pollin" else 30)
                scored = []
                for dp in found:
                    if in_stock_only and not _in_stock(dp):
                        continue
                    s, common = similarity.score(ref_tokens, similarity.tokenize(
                        " ".join(filter(None, [dp.description, dp.mpn, dp.category, *dp.parameters.values()]))))
                    ps, pm = similarity.parameter_score(ref.parameters, dp.parameters)
                    total = 0.6 * s + 0.4 * ps if pm else s
                    same = bool(ref.mpn and dp.mpn and ref.mpn.lower() == dp.mpn.lower())
                    if total >= 0.25 or same:
                        scored.append((total, _brief(dp, similarity=round(total, 3),
                                                     match="same part" if same else None, matched_on=common[:6])))
                scored.sort(key=lambda x: -x[0])
                result[d.name] = {"query": query, "results": [x[1] for x in scored[:limit]]}
        except Exception as e:  # noqa: BLE001
            result[d.name] = {"error": str(e)}
    return result


async def _digikey_alternatives(d: Distributor, ref: DistributorPart, in_stock_only: bool, limit: int) -> dict:
    dk = ref if ref.distributor == d.name else None
    if dk is None and ref.mpn:  # find the same product at DigiKey to use its exact parameter ids
        try:
            dk = await d.lookup(ref.mpn)
            if dk and (dk.mpn or "").lower() != ref.mpn.lower():
                dk = None
        except DistributorError:
            dk = None
    out: dict[str, Any] = {}
    if dk:
        subs = await d.substitutions(dk.sku)  # type: ignore[attr-defined]
        if in_stock_only:
            subs = [s for s in subs if (s.get("stock") or 0) > 0]
        out["digikey_substitutes"] = subs[:limit]
        ids = dk.meta.get("parameter_ids") or {}
        keys = [k for k in _key_parameters(dk.parameters) if k in ids]
        value_ids = {k: [ids[k][1]] for k in keys}
        attempt = None
        widened = False
        widened_to: dict[str, str] = {}
        while keys:
            raw = [{"ParameterId": ids[k][0], "FilterValues": [{"Id": v} for v in value_ids[k]]} for k in keys]
            attempt = await d.parametric_search(  # type: ignore[attr-defined]
                "", None, dk.meta.get("category_id"), in_stock_only, "price", limit + 1, raw_parameter_filters=raw)
            if (attempt["total_matches"] or 0) >= 3 or len(keys) == 1:
                break
            if not widened:
                # Compound values ('2.10mm ID, 6.30mm OD') are often too specific: accept every value
                # with the same main part ('2.10mm ID') before dropping a parameter altogether.
                widened = True
                available, _ = await d.filter_options(dk.meta.get("category_id"))  # type: ignore[attr-defined]
                by_id = {f.get("ParameterId"): f for f in available}
                changed = False
                for k in keys:
                    main = re.split(r",\s+", dk.parameters.get(k, ""))[0].strip()
                    if main and main != dk.parameters.get(k, "").strip():
                        similar_values = [v["ValueId"] for v in (by_id.get(ids[k][0]) or {}).get("FilterValues") or []
                                          if (v.get("ValueName") or "").startswith(main)]
                        if len(similar_values) > 1:
                            value_ids[k] = similar_values[:200]
                            widened_to[k] = f"{main} (any variant)"
                            changed = True
                if changed:
                    continue
            keys = keys[:-1]  # relax the least important parameter
        if attempt:
            same = [x for x in attempt["results"] if (x.mpn or "").lower() != (dk.mpn or "").lower()][:limit]
            out["same_key_parameters"] = {
                "category": {"id": attempt["category"]["id"], "name": dk.category},
                "matched_on": {k: widened_to.get(k, dk.parameters.get(k)) for k in keys},
                "total_matches": attempt["total_matches"],
                "results": [_brief(x) for x in same],
            }
        return out
    # no DigiKey twin: search by the reference's parameters (names/values matched loosely)
    filters = {k: v for k, v in ref.parameters.items() if similarity.parse_quantity(v)
               or any(x in k.lower() for x in ("package", "case", "gehäuse", "type", "dielectric"))}
    kind = ref.category or (ref.description or "")
    r = await d.parametric_search(kind, dict(list(filters.items())[:6]) or None, None, in_stock_only, "price", limit)  # type: ignore[attr-defined]
    out["same_parameters"] = {k: v for k, v in r.items() if k != "results"}
    out["same_parameters"]["results"] = [_brief(x) for x in r["results"]]
    return out


# --------------------------------------------------------------------------- projects

async def _project_category_id(create: bool = True) -> int | None:
    cat = await _find_by_name("part/category/", PROJECT_CATEGORY)
    if cat and cat.get("parent") is None:
        return cat["pk"]
    if not create:
        return None
    cat = await api().post("part/category/", {
        "name": PROJECT_CATEGORY, "description": "Projects (assemblies whose BOM lists the parts they need)",
    })
    return cat["pk"]


@mcp.tool()
async def list_projects(include_inactive: bool = False) -> list[dict]:
    """List projects (assembly parts in the projects category) with BOM size and how many could be built."""
    cat = await _project_category_id(create=False)
    if not cat:
        return []
    projects = await api().list_all(
        "part/", category=cat, cascade=True, assembly=True, active=None if include_inactive else True
    )
    out = []
    for p in projects:
        bom = await api().list_all("bom/", part=p["pk"], max_items=1000)
        can_build = min((b.get("can_build") or 0 for b in bom), default=0) if bom else 0
        out.append({**_part_summary(p), "bom_lines": len(bom), "can_build": can_build})
    return out


@mcp.tool()
async def create_project(
    name: str,
    description: str,
    keywords: str | None = None,
    link: str | None = None,
    image_url: str | None = None,
    subcategory: str | None = None,
) -> dict:
    """Create a project: an assembly part in the projects category (optionally a subcategory such as
    "Synths" or "Home Automation"). Add its parts afterwards with add_parts_to_project."""
    cat = await _project_category_id()
    if subcategory:
        cat = (await _ensure_tree_path(f"{PROJECT_CATEGORY}/{subcategory}", "part/category/"))["pk"]
    part = await api().post("part/", {
        "name": name, "description": _clip(description), "category": cat, "keywords": keywords or "",
        "link": link or "", "assembly": True, "component": False, "purchaseable": False, "active": True,
    })
    warnings = await _enrich_part(part["pk"], image_url, None, None)
    result: dict[str, Any] = {"project": _part_summary(part)}
    if warnings:
        result["warnings"] = warnings
    return result


_BOM_FIELDS = ("quantity", "reference", "note", "optional")


async def _why_not_on_bom(part_id: int) -> str | None:
    """InvenTree says "does not exist" of a part that is merely not marked as a component."""
    try:
        part = await api().get(f"part/{part_id}/")
    except (InvenTreeError, httpx.HTTPError):
        return None
    if part.get("component") is False:
        return f"'{part.get('name')}' is not marked as a component in InvenTree, so it cannot be on a BOM"
    return None


async def _write_bom(assembly_id: int, items: list[dict[str, Any]], remove_others: bool = False) -> dict:
    """One line after the other: InvenTree takes no list here. A line that fails does not stop the rest."""
    for it in items:
        if not str(it.get("part_id", "")).isdigit():
            raise ValueError("Every item needs a part_id (number)")
    wanted = [int(it["part_id"]) for it in items]
    twice = sorted({p for p in wanted if wanted.count(p) > 1})
    if twice:
        raise ValueError(f"Parts given more than once: {twice}. Use one item with the total quantity")
    if remove_others and not items:
        raise ValueError("remove_others without items would empty the BOM")
    assembly = await api().get(f"part/{assembly_id}/")
    if not assembly.get("assembly"):
        await api().patch(f"part/{assembly_id}/", {"assembly": True})
    lines: dict[int, list[dict]] = {}
    for b in await api().list_all("bom/", part=assembly_id, max_items=2000):
        if b.get("part", assembly_id) == assembly_id:  # not the lines inherited from a template part
            lines.setdefault(b["sub_part"], []).append(b)
    added, updated, unchanged, removed = [], [], [], []
    failed: dict[str, str] = {}
    for sub, it in zip(wanted, items):
        old = lines.get(sub, [])
        payload = {k: it[k] for k in _BOM_FIELDS if it.get(k) is not None}
        try:
            if len(old) > 1:
                raise ValueError("has several lines in this BOM; change them in InvenTree")
            if not old:
                new = await api().post("bom/", {"part": assembly_id, "sub_part": sub, "quantity": 1, **payload})
                lines[sub] = [new]
                added.append(sub)
            elif all(old[0].get(k) == v for k, v in payload.items()):
                unchanged.append(sub)
            else:
                await api().patch(f"bom/{old[0]['pk']}/", payload)
                updated.append(sub)
        except (InvenTreeError, httpx.HTTPError, ValueError) as exc:
            failed[str(sub)] = await _why_not_on_bom(sub) or explain(exc)
    for sub in [s for s in lines if s not in wanted] if remove_others else []:
        try:
            for b in lines[sub]:
                await api().delete(f"bom/{b['pk']}/")
            del lines[sub]
            removed.append(sub)
        except (InvenTreeError, httpx.HTTPError) as exc:
            failed[str(sub)] = f"not removed: {explain(exc)}"
    result: dict[str, Any] = {"added": added, "updated": updated, "unchanged": unchanged}
    if remove_others:
        result["removed"] = removed
    if failed:
        result["failed"] = failed
    return {**result, "bom_lines": sum(len(v) for v in lines.values())}


@mcp.tool()
async def set_bom(part_id: int, items: list[dict[str, Any]], remove_others: bool = False) -> dict:
    """Set the bill of materials of any part, e.g. a kit or a module; it becomes an assembly. items:
    [{"part_id": 12, "quantity": 4, "reference": "R1-R4", "note": "pull-ups", "optional": false}]. A part that is
    on the BOM already gets its line updated. Other lines stay, unless remove_others=true (needs the right to
    delete). Lines that fail are listed with the reason. project_status shows the BOM of any assembly."""
    return {"part_id": part_id, **await _write_bom(part_id, items, remove_others)}


@mcp.tool()
async def add_parts_to_project(project_id: int, items: list[dict[str, Any]]) -> dict:
    """Add or update BOM lines of a project. items: [{"part_id": 12, "quantity": 4, "reference": "R1-R4",
    "note": "pull-ups", "optional": false}]. A part already on the BOM gets its line updated."""
    return {"project_id": project_id, **await _write_bom(project_id, items)}


@mcp.tool()
async def remove_parts_from_project(project_id: int, part_ids: list[int]) -> dict:
    """Remove parts from a project's BOM."""
    bom = await api().list_all("bom/", part=project_id, max_items=2000)
    removed = []
    for b in bom:
        if b["sub_part"] in part_ids:
            await api().delete(f"bom/{b['pk']}/")
            removed.append(b["sub_part"])
    return {"project_id": project_id, "removed": removed}


@mcp.tool()
async def project_status(project_id: int, builds: float = 1, suggest_alternatives: bool = False) -> dict:
    """Bill of materials of a project for `builds` units: required vs. available stock per part,
    shortages, cheapest known supplier offer for the missing quantity and estimated purchase cost.
    suggest_alternatives=true also lists similar parts already in stock for each shortage."""
    project = await api().get(f"part/{project_id}/")
    bom = await api().list_all("bom/", part=project_id, sub_part_detail=True, max_items=2000)
    lines, cost_to_buy, cost_total = [], {}, {}

    async def line(b: dict) -> dict:
        sub = b.get("sub_part_detail") or {}
        required = float(b["quantity"]) * builds
        available = float(b.get("available_stock") or 0)
        subst = float(b.get("available_substitute_stock") or 0) + float(b.get("available_variant_stock") or 0)
        shortage = max(0.0, required - available)
        entry: dict[str, Any] = {
            "part_id": b["sub_part"],
            "part": sub.get("full_name") or sub.get("name"),
            "description": sub.get("description"),
            "reference": b.get("reference") or None,
            "required": required,
            "available": available,
            "shortage": shortage,
            "on_order": b.get("on_order"),
            "optional": b.get("optional") or None,
        }
        if subst:
            entry["substitute_or_variant_stock"] = subst
        offers = await _supplier_parts(b["sub_part"])
        best = None
        qty = shortage or required
        for o in offers:
            if not o["price_breaks"]:
                continue
            pack = o["pack_quantity"] or 1
            packs = math.ceil(qty / pack)  # price breaks and prices are per pack
            up = _unit_price_at(o["price_breaks"], packs)
            if not up:
                continue
            pack_price, cur = up
            enough = o["available"] is None or o["available"] * pack >= qty
            order_cost = packs * pack_price
            cand = (not enough, order_cost, o, pack_price, cur, packs)
            if best is None or cand[:2] < best[:2]:
                best = cand
        if best:
            _, order_cost, o, pack_price, cur, packs = best
            pack = o["pack_quantity"] or 1
            entry["best_offer"] = {
                "supplier": o["supplier"], "SKU": o["SKU"], "unit_price": round(pack_price / pack, 5),
                "currency": cur, "available": o["available"], "link": o["link"],
            }
            if pack > 1:
                entry["best_offer"].update({"pack_quantity": pack, "pack_price": pack_price, "packs_to_order": packs})
            cost_total[cur] = cost_total.get(cur, 0) + pack_price / pack * required
            if shortage:
                cost_to_buy[cur] = cost_to_buy.get(cur, 0) + order_cost
        elif shortage:
            entry["best_offer"] = None
        if shortage and suggest_alternatives:
            sim = await _find_similar(b["sub_part"], None, True, False, 5)
            entry["in_stock_alternatives"] = [
                {"part_id": r["id"], "name": r["name"], "in_stock": r.get("in_stock"), "similarity": r["similarity"]}
                for r in sim["results"]
                if r["similarity"] >= 0.5
            ][:3]
        return entry

    lines = await asyncio.gather(*(line(b) for b in bom))
    missing = [x for x in lines if x["shortage"] > 0 and not x.get("optional")]
    can_build = min((float(b.get("can_build") or 0) for b in bom if not b.get("optional")), default=0)
    return {
        "project": _part_summary(project),
        "builds": builds,
        "bom_lines": len(lines),
        "can_build_now": can_build,
        "lines_short": len(missing),
        "estimated_cost_to_buy_missing": {k: round(v, 2) for k, v in cost_to_buy.items()},
        "estimated_total_parts_cost": {k: round(v, 2) for k, v in cost_total.items()},
        "lines": lines,
    }


# --------------------------------------------------------------------------- escape hatch

@mcp.tool()
async def inventree_api(
    method: Literal["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
    path: str,
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | list | None = None,
) -> Any:
    """Raw InvenTree REST API call for anything the other tools don't cover (build orders, purchase
    orders, project codes, settings...). path is relative to /api/, e.g. "order/po/".
    Use OPTIONS on an endpoint to see its fields."""
    return await api().request(method, path, params=params, json=body)


def main() -> None:
    parser = argparse.ArgumentParser(prog="inventree-mcp", description="InvenTree MCP server")
    parser.add_argument("--http", action="store_true", help="serve over HTTP at /mcp instead of stdio; needs INVENTREE_MCP_AUTH_TOKEN")
    parser.add_argument("--host", default="127.0.0.1", help="address for --http (default: %(default)s)")
    parser.add_argument("--port", type=int, default=8000, help="port for --http (default: %(default)s)")
    args = parser.parse_args()
    if args.http:
        from .http_server import run_http

        run_http(mcp, args.host, args.port, api)
    else:
        mcp.run()


if __name__ == "__main__":
    main()
