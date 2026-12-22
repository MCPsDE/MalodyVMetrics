from __future__ import annotations

from typing import Any


def activity_snapshot(
    phase: str,
    context: dict[str, Any],
    trace: dict[str, Any],
) -> dict[str, Any] | None:
    replay = trace["replays"].get(context.get("replay_ref"), {})
    chart = trace["charts"].get(replay.get("chart_ref"), {})
    fragment = trace["fragments"].get(context.get("fragment_ref"), {})
    data = (
        fragment.get("stages", {}).get(phase)
        if phase in {"accuracy", "difficulty"}
        else chart.get("stages", {}).get(phase)
        if phase in {"classification", "labels", "segmentation"}
        else replay.get("stages", {}).get(phase)
    )
    if phase in {"selection", "fusion"}:
        data = context.get("aggregation")
    if not replay and not data:
        return None
    summary = {}
    for key, value in (data or {}).items():
        if isinstance(value, list):
            summary[f"{key}_count"] = len(value)
        else:
            summary[key] = value
    return {
        "replay_ref": context.get("replay_ref"),
        "fragment_ref": context.get("fragment_ref") if phase in {"accuracy", "difficulty"} else None,
        "file_name": replay.get("file_name"),
        "chart_path": replay.get("chart_path"),
        "player_name": replay.get("player_name"),
        "status": replay.get("status"),
        "rejection": replay.get("rejection"),
        "stage": phase,
        "data": summary,
    }
