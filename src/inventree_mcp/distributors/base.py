"""Common data model for distributor lookups."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class PriceBreak:
    quantity: int
    price: float
    currency: str


@dataclass
class DistributorPart:
    distributor: str
    sku: str
    mpn: str | None = None
    manufacturer: str | None = None
    description: str | None = None
    url: str | None = None
    image_url: str | None = None
    datasheet_url: str | None = None
    category: str | None = None
    stock: int | None = None
    price_breaks: list[PriceBreak] = field(default_factory=list)
    parameters: dict[str, str] = field(default_factory=dict)
    packaging: str | None = None
    min_order_qty: int | None = None
    lead_time: str | None = None
    availability: str | None = None  # textual availability when no stock count is published
    pack_quantity: int | None = None  # units per sales unit; prices are per pack when set
    meta: dict[str, Any] = field(default_factory=dict)  # connector-internal data, not shown

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("meta", None)
        return d


class DistributorError(RuntimeError):
    pass


class Distributor:
    """Base class. `name` must match the supplier company name used in InvenTree."""

    name: str = ""
    website: str = ""
    description: str = ""

    @property
    def configured(self) -> bool:
        return True

    async def search(self, query: str, limit: int = 10) -> list[DistributorPart]:
        raise NotImplementedError

    async def lookup(self, sku: str) -> DistributorPart | None:
        raise NotImplementedError

    # Distributors with a native parametric search (DigiKey) override these.
    supports_parametric: bool = False
    supports_keyword_search: bool = True


_CURRENCY_SYMBOLS = {"€": "EUR", "$": "USD", "£": "GBP", "¥": "CNY", "CHF": "CHF", "US$": "USD"}


def parse_price(text: str | float | int | None) -> float | None:
    """Parse localized price strings like '$1,234.56', '1.234,56 €', '0,1234 €'."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    dollar_style = "$" in str(text)  # $1,000 uses ',' for thousands
    s = re.sub(r"[^\d.,]", "", str(text))
    if not s:
        return None
    if "," in s and "." in s:
        # Whichever separator comes last is the decimal separator
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        # A single comma is a decimal separator ("0,123 €"); several are thousands separators
        s = s.replace(",", ".") if s.count(",") == 1 and not dollar_style else s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def currency_from_symbol(text: str | None, default: str = "USD") -> str:
    if not text:
        return default
    for sym, code in sorted(_CURRENCY_SYMBOLS.items(), key=lambda kv: -len(kv[0])):
        if sym in text:
            return code
    m = re.search(r"\b([A-Z]{3})\b", text)
    return m.group(1) if m else default


def parse_int(text: Any) -> int | None:
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return int(text)
    digits = re.sub(r"[^\d]", "", str(text))
    return int(digits) if digits else None


def fix_url(url: str | None) -> str | None:
    """Distributors sometimes return protocol-relative URLs ('//host/path')."""
    if not url:
        return None
    url = url.strip()
    return "https:" + url if url.startswith("//") else url
