"""Catalog of Wizlink activities, generated from the Designer assemblies by tools/generate_catalog.ps1."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).parent / "data" / "activities.json"


class CatalogError(ValueError):
    pass


@lru_cache(maxsize=1)
def _load() -> dict:
    if not DATA.exists():
        raise CatalogError(
            f"{DATA} is missing. Run: powershell -ExecutionPolicy Bypass -File tools\\generate_catalog.ps1"
        )
    return json.loads(DATA.read_text(encoding="utf-8"))


def wizlink_version() -> str | None:
    return _load().get("wizlink_version")


def all_activities() -> list[dict]:
    return _load()["activities"]


def full_name(entry: dict) -> str:
    return f"{entry['namespace']}.{entry['name']}"


def find(name: str) -> dict:
    """Find an activity by short name (AppClick) or full name (WorkflowActivities.Automation.AppClick)."""
    acts = all_activities()
    exact = [a for a in acts if full_name(a) == name]
    if exact:
        return exact[0]
    short = [a for a in acts if a["name"] == name]
    if len(short) == 1:
        return short[0]
    if len(short) > 1:
        raise CatalogError(
            f"'{name}' is ambiguous, use the full name: " + ", ".join(full_name(a) for a in short)
        )
    lowered = name.lower()
    hints = [full_name(a) for a in acts if lowered in a["name"].lower()][:10]
    raise CatalogError(f"Unknown activity '{name}'." + (f" Did you mean: {', '.join(hints)}" if hints else ""))


def find_by_xml(namespace: str, name: str) -> dict | None:
    for a in all_activities():
        if a["namespace"] == namespace and a["name"] == name:
            return a
    return None


def properties(entry: dict) -> dict[str, dict]:
    return {p["name"]: p for p in entry["properties"]}


def search(query: str | None = None, namespace: str | None = None) -> list[dict]:
    out = []
    q = (query or "").lower()
    for a in all_activities():
        if namespace and namespace.lower() not in a["namespace"].lower():
            continue
        hay = " ".join(
            [a["name"], a["namespace"], a.get("display_name", ""), a.get("description", "")]
        ).lower()
        if q and q not in hay:
            continue
        out.append(a)
    return out
