from __future__ import annotations

import math
import re
from typing import Any

from backend.app.adapters.osu import render_osu_chart


MALODY_PLAYBACK_TIME_TRANSFORM_ID = "malody-playback-time-scale"
MALODY_PLAYBACK_TIME_TRANSFORM_VERSION = "1.0.1"
_CUSTOM_SPEED_PATTERN = re.compile(r"(?:^|/)S((?:\d+(?:\.\d*)?|\.\d+))(?=/|$)")
_MOD_SPEEDS = {
    "Dash": 1.2,
    "Rush": 1.5,
    "Slow": 0.8,
}


def malody_playback_rate(replay: dict[str, Any]) -> float:
    if str(replay.get("source", "malody")).casefold() != "malody":
        return 1.0

    judge_settings = replay.get("judge_settings")
    if isinstance(judge_settings, dict) and judge_settings.get("speed") is not None:
        rate = float(judge_settings["speed"])
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError("Malody replay contains an invalid playback speed.")
        return rate

    custom_judge = replay.get("custom_judge")
    if isinstance(custom_judge, str):
        match = _CUSTOM_SPEED_PATTERN.search(custom_judge)
        if match:
            rate = float(match.group(1))
            if not math.isfinite(rate) or rate <= 0:
                raise ValueError("Malody replay contains an invalid custom playback speed.")
            return rate

    mods = replay.get("mods")
    if not isinstance(mods, list):
        mods = []
    for mod in ("Rush", "Dash", "Slow"):
        if mod in mods:
            return _MOD_SPEEDS[mod]
    return 1.0


def scale_malody_chart_timeline(
    chart: dict[str, Any],
    playback_rate: float,
) -> dict[str, Any]:
    if playback_rate == 1.0:
        return chart
    if not math.isfinite(playback_rate) or playback_rate <= 0:
        raise ValueError("Malody playback speed must be a positive finite number.")

    inverse_rate = 1.0 / playback_rate
    notes = [
        {
            **note,
            "start_ms": float(note["start_ms"]) * inverse_rate,
            "end_ms": float(note.get("end_ms", note["start_ms"])) * inverse_rate,
        }
        for note in chart.get("notes", [])
    ]
    timing_points = [
        {
            **point,
            "offset_ms": float(point["offset_ms"]) * inverse_rate,
            "bpm": float(point["bpm"]) * playback_rate,
        }
        for point in chart.get("timing_points", [])
    ]
    overall_difficulty = float(chart.get("overall_difficulty", 8.0))
    scaled_chart = {
        **chart,
        "notes": notes,
        "timing_points": timing_points,
        "classifier_origin_ms": float(
            chart.get(
                "classifier_origin_ms",
                min(float(note["start_ms"]) for note in chart["notes"]),
            )
        ) * inverse_rate,
        "main_bpm": (
            float(chart["main_bpm"]) * playback_rate
            if chart.get("main_bpm") is not None
            else None
        ),
        "playback_time_transform": {
            "id": MALODY_PLAYBACK_TIME_TRANSFORM_ID,
            "version": MALODY_PLAYBACK_TIME_TRANSFORM_VERSION,
            "playback_rate": playback_rate,
            "time_scale": inverse_rate,
        },
    }
    scaled_chart["osu_text"] = render_osu_chart(
        notes,
        overall_difficulty,
        timing_points=timing_points,
    )
    return scaled_chart


def scale_observations_to_playback_time(
    observations: list[dict[str, Any]],
    playback_rate: float,
) -> list[dict[str, Any]]:
    if playback_rate == 1.0:
        return observations
    if not math.isfinite(playback_rate) or playback_rate <= 0:
        raise ValueError("Malody playback speed must be a positive finite number.")

    inverse_rate = 1.0 / playback_rate
    time_fields = ("time_ms", "event_time_ms", "delta_ms")
    return [
        {
            **observation,
            **{
                field: (
                    float(observation[field]) * inverse_rate
                    if observation.get(field) is not None
                    else None
                )
                for field in time_fields
                if field in observation
            },
        }
        for observation in observations
    ]
