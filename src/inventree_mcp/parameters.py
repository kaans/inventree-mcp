"""Parameters of parts. Every value belongs to a template (the type, e.g. "Capacitance").

InvenTree lets only staff users create templates, so a missing one must not stop the other values.
"""

from __future__ import annotations

import difflib
import re
from typing import Any, Iterable

import httpx

from .client import InvenTreeClient, InvenTreeError
from .errors import explain

PART = "part.part"
MAX_VALUE = 500
NEEDS_STAFF = "InvenTree lets only staff users create parameter templates"


def _key(name: str) -> str:
    return name.strip().casefold()


def _loose(name: str) -> str:
    return re.sub(r"[\W_]+", "", name).casefold()


class Templates:
    """All templates, read once per call."""

    def __init__(self, client: InvenTreeClient, rows: Iterable[dict[str, Any]]) -> None:
        self._client = client
        self.rows = list(rows)
        self._by_name: dict[str, dict[str, Any]] = {}
        for t in self.rows:
            self._by_name.setdefault(_key(t["name"]), t)
        self._may_create = True

    @classmethod
    async def load(cls, client: InvenTreeClient) -> "Templates":
        return cls(client, await client.list_all("parameter/template/", ordering="name"))

    def find(self, name: str) -> dict[str, Any] | None:
        return self._by_name.get(_key(name))

    def similar(self, name: str, n: int = 5) -> list[str]:
        """Names spelled alike or containing the words, best first."""
        wanted = _loose(name)
        if not wanted:
            return []
        scored = []
        for t in self.rows:
            other = _loose(t["name"])
            score = difflib.SequenceMatcher(None, wanted, other).ratio()
            if wanted in other or (len(other) > 2 and other in wanted):
                score = max(score, 0.75 + score / 4)
            if score >= 0.6:
                scored.append((-score, t["name"]))
        return [name for _, name in sorted(scored)[:n]]

    def same_but_for_spelling(self, name: str) -> list[str]:
        return [t["name"] for t in self.rows if _loose(t["name"]) == _loose(name)]

    async def create(self, name: str, units: str = "", description: str = "", choices: str = "") -> dict[str, Any]:
        if not self._may_create:
            raise InvenTreeError(NEEDS_STAFF, 403)
        payload = {"name": name.strip()[:100], "units": units, "description": description[:250]}
        if choices:
            payload["choices"] = choices
        try:
            t = await self._client.post("parameter/template/", payload)
        except InvenTreeError as exc:
            if exc.status != 403:
                raise
            self._may_create = False
            raise InvenTreeError(NEEDS_STAFF, 403) from exc
        self.rows.append(t)
        self._by_name[_key(t["name"])] = t
        return t


async def read(client: InvenTreeClient, model_id: int, model_type: str = PART) -> list[dict[str, Any]]:
    return await client.list_all(
        "parameter/", model_type=model_type, model_id=model_id, template_detail=True, max_items=500
    )


def as_dict(rows: Iterable[dict[str, Any]]) -> dict[str, str]:
    return {r["template_detail"]["name"]: r.get("data") for r in rows if (r.get("template_detail") or {}).get("name")}


async def write(
    client: InvenTreeClient,
    templates: Templates,
    model_id: int,
    values: dict[str, Any],
    create_missing: bool = True,
    model_type: str = PART,
) -> dict[str, Any]:
    """Sets what can be set. failed: name -> reason; the other values are stored all the same."""
    current = {p["template"]: p for p in await read(client, model_id, model_type)}
    changed: list[str] = []
    unchanged: list[str] = []
    shortened: list[str] = []
    failed: dict[str, str] = {}
    for name, value in values.items():
        text = "" if value is None else str(value).strip()
        if not text:
            continue
        try:
            template = templates.find(name)
            if template is None:
                if not create_missing:
                    raise InvenTreeError("no such template")
                template = await templates.create(name)
            if len(text) > MAX_VALUE:
                text = text[:MAX_VALUE]
                shortened.append(name)
            old = current.get(template["pk"])
            if old and old.get("data") == text:
                unchanged.append(name)
                continue
            if old:
                new = await client.patch(f"parameter/{old['pk']}/", {"data": text})
            else:
                new = await client.post(
                    "parameter/",
                    {"template": template["pk"], "model_type": model_type, "model_id": model_id, "data": text},
                )
            current[template["pk"]] = new
            changed.append(name)
        except (InvenTreeError, httpx.HTTPError) as exc:
            reason = explain(exc)
            if templates.find(name) is None:
                alike = templates.similar(name)
                reason = f"no template of this name, not created: {reason}"
                if alike:
                    reason += f". Existing ones that may fit: {', '.join(alike)}"
            failed[name] = reason
    out: dict[str, Any] = {"changed": changed, "unchanged": unchanged}
    if shortened:
        out["shortened_to_500_characters"] = shortened
    if failed:
        out["failed"] = failed
    return out
