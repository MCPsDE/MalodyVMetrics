from __future__ import annotations

import re
import json
from pathlib import Path
from typing import Any

from backend.app.store import Store


class ChartPolicyExclusion(Exception):
    pass


def exclusion_settings(store: Store) -> dict[str, Any]:
    saved = store.get_setting("exclusion_policy", {})
    return {"exclude_vibro": saved.get("exclude_vibro", True) is True}


def vibro_labels(chart: dict[str, Any], patterns: list[dict[str, Any]] | None = None) -> list[str]:
    candidates: list[str] = []
    for source in (chart, chart.get("meta") or {}):
        for key in ("tags", "tag", "version"):
            value = source.get(key)
            if isinstance(value, str):
                candidates.append(value)
            elif isinstance(value, list):
                candidates.extend(str(item) for item in value)
    for pattern in patterns or []:
        candidates.extend(str(pattern.get(key) or "") for key in ("subtype", "label", "SpecificType"))
    return sorted({
        value for value in candidates
        if re.search(r"(?<![a-z])vibro(?![a-z])", value, re.IGNORECASE)
    })


def filter_chart_blacklist(
    store: Store, items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    blocked = {entry["chart_hash"] for entry in store.list_chart_blacklist()}
    rejected = [item for item in items if str(item.get("chart_hash", "")).lower() in blocked]
    kept = [item for item in items if str(item.get("chart_hash", "")).lower() not in blocked]
    return kept, rejected


def read_chart_tags(path: Path) -> list[str]:
    raw = path.read_bytes()
    if path.suffix.lower() == ".mc_":
        from backend.app.adapters.malody import extract_mc_chart_bytes
        raw = extract_mc_chart_bytes(raw, str(path))
    if b"vibro" not in raw.lower():
        return []
    if path.suffix.lower() == ".osu":
        text = raw.decode("utf-8-sig")
        metadata = text.split("[HitObjects]", 1)[0]
        return re.findall(r"(?im)^(?:Tags|Version)\s*:\s*(.*)$", metadata)
    data = json.loads(raw.decode("utf-8-sig"))
    meta = data.get("meta") or {}
    tags: list[str] = []
    for source in (data, meta):
        for key in ("tags", "tag", "version"):
            value = source.get(key)
            if isinstance(value, str):
                tags.append(value)
            elif isinstance(value, list):
                tags.extend(str(item) for item in value)
    return tags
