from __future__ import annotations

from typing import Any


def joined_components(
    selected: list[dict[str, Any]],
    od_weights: list[float],
    overall_difficulty: float,
    scope: str,
    miss_window: int,
    difficulty_values: dict[str, Any],
    accuracy: float | None,
    score: float | None,
    note_count: int,
    observation_count: int,
    end_ms: float,
    od_weight_by: str,
) -> dict[str, Any]:
    cursor = 0.0
    timeline = []
    total_weight = sum(od_weights)
    for index, (fragment, od_weight) in enumerate(zip(selected, od_weights)):
        source_start = float(fragment["start_ms"])
        duration = float(fragment.get("timeline_duration_seconds", fragment["duration_seconds"])) * 1000.0
        source_end = source_start + duration
        notes = fragment["notes"]
        first_note = min((float(note["start_ms"]) for note in notes), default=source_start)
        last_note = max(
            (float(note.get("end_ms", note["start_ms"])) for note in notes),
            default=source_end,
        )
        timeline.append({
            "index": index + 1,
            "fragment_id": fragment["id"],
            "replay_name": fragment.get("replay_name"),
            "chart_name": fragment.get("chart_name"),
            "source_start_ms": source_start,
            "source_end_ms": source_end,
            "joined_start_ms": cursor,
            "joined_end_ms": cursor + duration,
            "first_note_ms": cursor + first_note - source_start,
            "last_note_ms": cursor + last_note - source_start,
            "leading_blank_ms": max(0.0, first_note - source_start),
            "trailing_blank_ms": max(0.0, source_end - last_note),
            "note_count": len(notes),
            "overall_difficulty": fragment["overall_difficulty"],
            "od_weight": od_weight,
            "od_weight_fraction": od_weight / total_weight if total_weight else None,
        })
        cursor += duration
    return {
        "format": "joined-components-1",
        "available": score is not None,
        "scope": scope,
        "miss_window_ms": miss_window,
        "tail_window_ms": miss_window * 1.5 if scope == "LN" else None,
        "od_weight_by": od_weight_by,
        "overall_difficulty": overall_difficulty,
        "total_od_weight": total_weight,
        "rc_value": difficulty_values.get("rcValue"),
        "ln_value": difficulty_values.get("lnValue"),
        "difficulty": difficulty_values.get("rcValue" if scope == "RC" else "lnValue"),
        "accuracy_fraction": accuracy,
        "score": score,
        "duration_seconds": end_ms / 1000.0,
        "note_count": note_count,
        "observation_count": observation_count,
        "timeline": timeline,
        "preserves_fragment_order": True,
        "preserves_boundary_blanks": True,
        "formula": "difficulty+abs(difficulty)*(accuracy/0.95-1)",
    }
