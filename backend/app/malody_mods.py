from __future__ import annotations

import copy
import math
from typing import Any

from .adapters.osu import render_osu_chart


MALODY_MOD_TRANSFORM_ID = "malody-key-mod-chart-transform"
MALODY_MOD_TRANSFORM_VERSION = "1.0.1"

_INT32_MIN = -(1 << 31)
_INT32_MAX = (1 << 31) - 1
_MBIG = _INT32_MAX
_MSEED = 161803398
_MOD_BITS = {"Luck": 1 << 1, "Flip": 1 << 2, "Thumb": 1 << 12, "Less": 1 << 13}


class _DotNetRandom:
    """The subtractive System.Random sequence used by Malody's Unity client."""

    def __init__(self, seed: int) -> None:
        subtraction = _INT32_MAX if seed == _INT32_MIN else abs(seed)
        value = _MSEED - subtraction
        if value < 0:
            value += _MBIG
        self._seed_array = [0] * 56
        self._seed_array[55] = value
        previous = 1
        for index in range(1, 55):
            slot = (21 * index) % 55
            self._seed_array[slot] = previous
            previous = value - previous
            if previous < 0:
                previous += _MBIG
            value = self._seed_array[slot]
        for _ in range(4):
            for index in range(1, 56):
                value = self._seed_array[index] - self._seed_array[1 + (index + 30) % 55]
                if value < 0:
                    value += _MBIG
                self._seed_array[index] = value
        self._inext = 0
        self._inextp = 21

    def _sample_int(self) -> int:
        self._inext += 1
        if self._inext >= 56:
            self._inext = 1
        self._inextp += 1
        if self._inextp >= 56:
            self._inextp = 1
        value = self._seed_array[self._inext] - self._seed_array[self._inextp]
        if value == _MBIG:
            value -= 1
        if value < 0:
            value += _MBIG
        self._seed_array[self._inext] = value
        return value

    def next(self, maximum: int) -> int:
        if maximum < 0:
            raise ValueError("Random maximum must be non-negative.")
        return int((self._sample_int() * (1.0 / _MBIG)) * maximum)

    def next_double(self) -> float:
        return self._sample_int() * (1.0 / _MBIG)


def _mods(replay: dict[str, Any]) -> set[str]:
    names = replay.get("mods")
    if isinstance(names, list):
        return {name for name in names if isinstance(name, str)}
    mask = replay.get("mods_mask")
    if type(mask) is not int:
        return set()
    return {name for name, bit in _MOD_BITS.items() if mask & bit}


def malody_mod_transform_cache_identity(replay: dict[str, Any]) -> dict[str, Any] | None:
    mods = _mods(replay)
    if not mods.intersection({"Less", "Thumb", "Luck"}):
        return None
    return {
        "id": MALODY_MOD_TRANSFORM_ID,
        "version": MALODY_MOD_TRANSFORM_VERSION,
        "mods": sorted(mods.intersection({"Less", "Thumb", "Flip", "Invert"})),
        "random_seed": replay.get("random_seed") if "Luck" in mods else None,
    }


def _finite_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Malody {label} must be a finite number.")
    normalized = float(value)
    if not math.isfinite(normalized):
        raise ValueError(f"Malody {label} must be a finite number.")
    return normalized


def _column_count(chart: dict[str, Any]) -> int:
    value = chart.get("key_count")
    if value is None:
        meta = chart.get("meta")
        mode_ext = meta.get("mode_ext") if isinstance(meta, dict) else None
        value = mode_ext.get("column") if isinstance(mode_ext, dict) else None
    if type(value) is not int or value < 1:
        raise ValueError("Malody chart is missing a valid key count for lane conversion.")
    return value


def _prepare_notes(chart: dict[str, Any], mods: set[str]) -> tuple[list[dict[str, Any]], int]:
    raw_notes = chart.get("notes")
    if not isinstance(raw_notes, list):
        raise ValueError("Malody chart notes must be a list for Mod conversion.")
    column_count = _column_count(chart)
    notes = []
    seen_ids: set[str] = set()
    for position, raw_note in enumerate(raw_notes):
        if not isinstance(raw_note, dict):
            raise ValueError(f"Malody note {position} must be an object.")
        note = copy.deepcopy(raw_note)
        note_id = note.get("id")
        if not isinstance(note_id, str) or not note_id or note_id in seen_ids:
            raise ValueError(f"Malody note {position} must have a unique original ID.")
        seen_ids.add(note_id)
        lane = note.get("lane")
        if type(lane) is not int or lane < 0 or lane >= column_count:
            raise ValueError(f"Malody note {note_id} has an invalid lane.")
        start_ms = _finite_number(note.get("start_ms"), f"note {note_id} start_ms")
        end_ms = _finite_number(note.get("end_ms", start_ms), f"note {note_id} end_ms")
        if end_ms < start_ms:
            raise ValueError(f"Malody note {note_id} ends before it starts.")
        note["start_ms"] = start_ms
        note["end_ms"] = end_ms
        note["kind"] = "hold" if note.get("kind") == "hold" or end_ms > start_ms else "tap"
        if "Thumb" in mods:
            start_offset = note.get("mod_start_offset_ms")
            end_offset = note.get("mod_end_offset_ms")
            if type(start_offset) is not int or type(end_offset) is not int:
                raise ValueError(f"Malody note {note_id} is missing its Mod integer offsets.")
            note["_offset_int"] = start_offset
            note["_end_offset_int"] = end_offset
        else:
            note["_offset_int"] = int(round(start_ms))
            note["_end_offset_int"] = int(round(end_ms))
        if "Less" in mods:
            denominator = note.get("beat_denominator")
            if type(denominator) is not int or denominator <= 0:
                raise ValueError(f"Malody note {note_id} is missing its exact reduced beat denominator.")
        notes.append(note)
    notes.sort(key=lambda note: (note["_offset_int"], note["lane"]))
    return notes, column_count


def _less_threshold(chart: dict[str, Any]) -> int:
    bpm = _finite_number(chart.get("main_bpm"), "main_bpm required by Less")
    if bpm <= 0:
        raise ValueError("Malody main_bpm must be positive for Less conversion.")
    if bpm < 150:
        return 4
    if bpm < 200:
        return 3
    return 2


def _remove_less_notes(notes: list[dict[str, Any]], threshold: int) -> list[dict[str, Any]]:
    return [note for note in notes if note["beat_denominator"] <= threshold]


def _thumb_remove_notes(notes: list[dict[str, Any]], column_count: int) -> list[dict[str, Any]]:
    random = _DotNetRandom(column_count)
    pending: list[int | None] = [None] * column_count
    removed: set[int] = set()
    current_time: int | None = None

    def handle_line() -> None:
        count_holds = sum(
            notes[index]["kind"] == "hold"
            for index in pending
            if index is not None
        )
        count_notes = sum(
            notes[index]["kind"] != "hold"
            for index in pending
            if index is not None
        )
        if count_holds + count_notes <= 2:
            return

        if count_holds == 0:
            while count_notes > 2:
                lane = random.next(column_count)
                index = pending[lane]
                if index is None:
                    continue
                removed.add(index)
                pending[lane] = None
                count_notes -= 1
        elif count_holds == 1:
            while count_notes > 1:
                lane = random.next(column_count)
                index = pending[lane]
                if index is None or notes[index]["kind"] == "hold":
                    continue
                removed.add(index)
                pending[lane] = None
                count_notes -= 1
        else:
            while count_notes > 1:
                lane = random.next(column_count)
                index = pending[lane]
                if index is None or notes[index]["kind"] == "hold":
                    continue
                removed.add(index)
                pending[lane] = None
                count_notes -= 1

            while count_notes + count_holds > 2:
                lane = random.next(column_count)
                index = pending[lane]
                if index is None or notes[index]["kind"] != "hold":
                    continue
                if random.next_double() > 0.5:
                    continue
                removed.add(index)
                pending[lane] = None
                count_holds -= 1

    for index, note in enumerate(notes):
        note_time = note["_offset_int"]
        if current_time is None:
            current_time = note_time
        if note_time != current_time:
            handle_line()
            for lane, pending_index in enumerate(pending):
                if (
                    pending_index is not None
                    and notes[pending_index]["_end_offset_int"] <= note_time
                ):
                    pending[lane] = None
            current_time = note_time
        pending[note["lane"]] = index
    handle_line()
    return [note for index, note in enumerate(notes) if index not in removed]


def _lane_mapping(replay: dict[str, Any], mods: set[str], column_count: int) -> tuple[list[int], str]:
    if "Luck" in mods:
        seed = replay.get("random_seed")
        if type(seed) is not int or not _INT32_MIN <= seed <= _INT32_MAX:
            raise ValueError("Malody Luck replay is missing its signed 32-bit random_seed.")
        mapping = list(range(column_count))
        random = _DotNetRandom(seed)
        for index in range(column_count):
            selected = random.next(index + 1)
            mapping[index], mapping[selected] = mapping[selected], mapping[index]
        return mapping, "luck"
    if "Flip" in mods:
        return list(reversed(range(column_count))), "flip"
    return list(range(column_count)), "identity"


def _render_transformed_chart(chart: dict[str, Any], notes: list[dict[str, Any]]) -> dict[str, Any]:
    origin_ms = min((note["start_ms"] for note in notes), default=None)
    if origin_ms is None:
        origin_ms = _finite_number(chart.get("classifier_origin_ms", 0.0), "classifier_origin_ms")
    rendered_notes = []
    for note in notes:
        rendered = {key: value for key, value in note.items() if not key.startswith("_")}
        rendered["start_ms"] = note["start_ms"] - origin_ms
        rendered["end_ms"] = note["end_ms"] - origin_ms
        rendered_notes.append(rendered)
    timing_points = []
    for point in chart.get("timing_points") or []:
        if not isinstance(point, dict):
            raise ValueError("Malody chart timing_points must contain objects.")
        timing_points.append({
            **point,
            "offset_ms": _finite_number(point.get("offset_ms"), "timing point offset_ms") - origin_ms,
            "bpm": _finite_number(point.get("bpm"), "timing point bpm"),
        })
    transformed = copy.deepcopy(chart)
    transformed["notes"] = [
        {key: value for key, value in note.items() if not key.startswith("_")}
        for note in notes
    ]
    transformed["timing_points"] = timing_points
    transformed["classifier_origin_ms"] = origin_ms
    transformed["osu_text"] = render_osu_chart(
        rendered_notes,
        _finite_number(chart.get("overall_difficulty", 8.0), "overall_difficulty"),
        timing_points=timing_points,
    )
    return transformed


def prepare_malody_mod_chart(chart: dict[str, Any], replay: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a Malody key chart transformed to match its replay Mods."""
    mods = _mods(replay)
    if "Luck" in mods and {"Flip", "Invert"}.intersection(mods):
        raise ValueError("Malody Luck cannot be combined with Flip or Invert.")
    target_mods = {"Less", "Thumb", "Luck"}
    if not mods.intersection(target_mods):
        return chart

    notes, column_count = _prepare_notes(chart, mods)
    applied: list[str] = []
    if "Less" in mods:
        notes = _remove_less_notes(notes, _less_threshold(chart))
        applied.append("Less")
    if "Thumb" in mods:
        notes = _thumb_remove_notes(notes, column_count)
        applied.append("Thumb")

    lane_mapping, mapping_kind = _lane_mapping(replay, mods, column_count)
    if mapping_kind == "luck":
        applied.append("Luck")
    elif mapping_kind == "flip":
        applied.append("Flip")
    for note in notes:
        note["lane"] = lane_mapping[note["lane"]]
    notes.sort(key=lambda note: (note["_offset_int"], note["lane"], note["id"]))
    transformed = _render_transformed_chart(chart, notes)
    lane_transform = {
        "kind": mapping_kind,
        "source_to_play_lane": lane_mapping,
        "applied": mapping_kind != "identity",
        "flip_suppressed_by_luck": "Luck" in mods and "Flip" in mods,
    }
    transformed["malody_mod_transform"] = {
        "id": MALODY_MOD_TRANSFORM_ID,
        "version": MALODY_MOD_TRANSFORM_VERSION,
        "applied_mods": applied,
        "lane_mapping": lane_transform,
        "alignment_skip_replay_flip": mapping_kind != "identity",
    }
    return transformed
