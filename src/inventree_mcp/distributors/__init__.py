"""Distributor connectors."""

from __future__ import annotations

from ..config import Settings
from .base import Distributor, DistributorError, DistributorPart, PriceBreak
from .digikey import DigiKey
from .lcsc import LCSC
from .mouser import Mouser
from .pollin import Pollin

__all__ = ["Distributor", "DistributorError", "DistributorPart", "PriceBreak", "build_distributors"]


def build_distributors(settings: Settings) -> dict[str, Distributor]:
    """Return distributors keyed by lower-case name."""
    ds: list[Distributor] = [
        Mouser(settings.mouser_api_key),
        DigiKey(
            settings.digikey_client_id,
            settings.digikey_client_secret,
            settings.digikey_site,
            settings.digikey_language,
            settings.digikey_currency,
        ),
        LCSC(settings.lcsc_enabled),
        Pollin(settings.pollin_enabled),
    ]
    return {d.name.lower(): d for d in ds}
