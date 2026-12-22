from __future__ import annotations

import hashlib
import io
import json
import math
import zipfile
import zlib
from pathlib import Path
from typing import Any
from math import gcd

from .osu import render_osu_chart


class MalodyFormatError(ValueError):
    pass


_INT32_MIN = -(1 << 31)
_INT32_MAX = (1 << 31) - 1
_FLOAT32_MAX = 3.4028234663852886e38
_NOTE_TYPES = {0, 1, 2, 3, 4}


def _integer(value: Any, label: str, *, int32: bool = False) -> int:
    if type(value) is not int:
        raise MalodyFormatError(f"Malody .mc {label} must be an integer.")
    if int32 and not _INT32_MIN <= value <= _INT32_MAX:
        raise MalodyFormatError(f"Malody .mc {label} is outside the signed 32-bit range.")
    return value


def _finite_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MalodyFormatError(f"Malody .mc {label} must be a finite number.")
    try:
        normalized = float(value)
    except OverflowError as error:
        raise MalodyFormatError(f"Malody .mc {label} must be a finite number.") from error
    if not math.isfinite(normalized):
        raise MalodyFormatError(f"Malody .mc {label} must be a finite number.")
    return normalized


def _fraction_value(raw_beat: Any, label: str, *, allow_invalid: bool = False) -> float | None:
    if not isinstance(raw_beat, list) or len(raw_beat) not in (2, 3):
        raise MalodyFormatError(f"Invalid Malody beat fraction for {label}: {raw_beat!r}")
    values = [_integer(part, f"{label} fraction", int32=True) for part in raw_beat]
    if len(values) == 2:
        numerator, denominator = values
        integer = 0
    else:
        integer, numerator, denominator = values
    if denominator == 0:
        if allow_invalid:
            return None
        raise MalodyFormatError(f"Malody .mc {label} contains a zero-denominator beat.")
    try:
        beat = integer + numerator / denominator
    except OverflowError as error:
        raise MalodyFormatError(f"Malody .mc {label} fraction is outside the numeric range.") from error
    if not math.isfinite(beat):
        raise MalodyFormatError(f"Malody .mc {label} fraction must be finite.")
    return beat


def _beat_value(raw_beat: Any, label: str = "beat") -> float:
    beat = _fraction_value(raw_beat, label)
    if beat is None:
        raise MalodyFormatError(f"Malody .mc {label} is invalid.")
    return beat


def _optional_beat_value(raw_beat: Any, label: str) -> float | None:
    if raw_beat is None:
        return None
    return _fraction_value(raw_beat, label, allow_invalid=True)


def _optional_text(value: Any, label: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise MalodyFormatError(f"Malody .mc {label} must be text.")
    return value


def _beat_denominator(raw_beat: Any, label: str) -> int:
    if not isinstance(raw_beat, list) or len(raw_beat) not in (2, 3):
        raise MalodyFormatError(f"Invalid Malody beat fraction for {label}: {raw_beat!r}")
    values = [_integer(part, f"{label} fraction", int32=True) for part in raw_beat]
    numerator, denominator = (values if len(values) == 2 else values[1:])
    if denominator == 0:
        raise MalodyFormatError(f"Malody .mc {label} contains a zero-denominator beat.")
    return abs(denominator) // gcd(numerator, denominator)


def _main_bpm(chart_data: dict[str, Any], time_points: list[tuple[float, float, float]], notes: list[dict[str, Any]]) -> float:
    song = chart_data.get("meta", {}).get("song") or {}
    declared_bpm = song.get("bpm") if isinstance(song, dict) else None
    if isinstance(declared_bpm, (int, float)) and not isinstance(declared_bpm, bool) and declared_bpm > 0:
        return float(declared_bpm)
    if len(time_points) == 1:
        return time_points[0][1]

    last_offset = max([point[2] for point in time_points] + [float(note["end_ms"]) for note in notes])
    durations: dict[int, float] = {}
    start_offset = 0.0
    for index, (_, bpm, offset) in enumerate(time_points):
        end_offset = time_points[index + 1][2] if index + 1 < len(time_points) else last_offset
        rounded_bpm = int(round(bpm * 100))
        durations[rounded_bpm] = durations.get(rounded_bpm, 0.0) + end_offset - start_offset
        start_offset = end_offset
    selected_bpm = max(durations, key=durations.get)
    return selected_bpm / 100.0


def _reject_json_constant(value: str) -> None:
    raise MalodyFormatError(f"Malody .mc contains the non-standard JSON number {value}.")


def _beat_times(chart_data: dict[str, Any]) -> tuple[list[tuple[float, float, float]], Any]:
    time_points = chart_data.get("time")
    if not isinstance(time_points, list) or not time_points:
        raise MalodyFormatError("Malody .mc chart has no BPM time points.")
    normalized = []
    for index, item in enumerate(time_points):
        if not isinstance(item, dict):
            raise MalodyFormatError(f"Malody .mc time[{index}] must be an object.")
        bpm = _finite_number(item.get("bpm"), f"time[{index}].bpm")
        if bpm <= 0 or not math.isfinite(bpm):
            raise MalodyFormatError("Malody .mc chart contains an invalid BPM.")
        beat = _beat_value(item.get("beat"), f"time[{index}].beat")
        delay = _finite_number(item.get("delay", 0), f"time[{index}].delay")
        if abs(delay) > _FLOAT32_MAX:
            raise MalodyFormatError(f"Malody .mc time[{index}].delay is outside the float range.")
        normalized.append((beat, bpm, delay))
    normalized.sort(key=lambda item: item[0])

    offsets: list[tuple[float, float, float]] = []
    first_beat, first_bpm, first_delay = normalized[0]
    first_offset = 2.0 * first_delay
    if not math.isfinite(first_offset):
        raise MalodyFormatError("Malody .mc initial BPM delay produces a non-finite time offset.")
    offsets.append((first_beat, first_bpm, first_offset))
    current_offset = first_offset
    previous_beat = first_beat
    previous_bpm = first_bpm
    for beat, bpm, delay in normalized[1:]:
        current_offset += (beat - previous_beat) * 60000.0 / previous_bpm
        current_offset += delay
        if not math.isfinite(current_offset):
            raise MalodyFormatError("Malody .mc BPM timeline produces a non-finite time offset.")
        offsets.append((beat, bpm, current_offset))
        previous_beat = beat
        previous_bpm = bpm
    return offsets, normalized


def _offset_at_beat(beat: float, time_points: list[tuple[float, float, float]]) -> float:
    selected = time_points[0]
    for point in time_points[1:]:
        if point[0] > beat:
            break
        selected = point
    offset = selected[2] + (beat - selected[0]) * 60000.0 / selected[1]
    if not math.isfinite(offset):
        raise MalodyFormatError("Malody .mc beat timeline produces a non-finite note time.")
    return offset


def parse_mc_chart(path: Path, *, include_file_fingerprint: bool = True) -> dict[str, Any]:
    raw = path.read_bytes()
    return _parse_mc_chart_bytes(raw, path, include_file_fingerprint=include_file_fingerprint)


def parse_mc_chart_archive(path: Path, *, include_file_fingerprint: bool = True) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise MalodyFormatError(f"Cannot read Malody chart archive {path}: {error}") from error
    chart = _parse_mc_chart_bytes(
        extract_mc_chart_bytes(raw, str(path)),
        path,
        include_file_fingerprint=False,
    )
    if include_file_fingerprint:
        chart["file_fingerprint"] = hashlib.sha256(raw).hexdigest()
    return chart


def extract_mc_chart_bytes(raw: bytes, source: str = "<chart>") -> bytes:
    try:
        archive_buffer = io.BytesIO(raw)
        if not zipfile.is_zipfile(archive_buffer):
            return raw
        archive_buffer.seek(0)
        with zipfile.ZipFile(archive_buffer) as archive:
            chart_entries = [
                entry
                for entry in archive.infolist()
                if not entry.is_dir() and Path(entry.filename).suffix.casefold() == ".mc"
            ]
            if len(chart_entries) != 1:
                raise MalodyFormatError(
                    f"Malody .mc_ archive {source} must contain exactly one .mc chart; found {len(chart_entries)}."
                )
            return archive.read(chart_entries[0])
    except (OSError, zipfile.BadZipFile, NotImplementedError, RuntimeError, zlib.error) as error:
        raise MalodyFormatError(f"Cannot read Malody .mc_ archive {source}: {error}") from error


def _parse_mc_chart_bytes(
    raw: bytes,
    path: Path,
    *,
    include_file_fingerprint: bool = True,
) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8-sig")
        data = json.loads(text, parse_constant=_reject_json_constant)
    except MalodyFormatError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
        raise MalodyFormatError(f"Malody chart is not valid JSON UTF-8: {error}") from error
    try:
        if not isinstance(data, dict):
            raise MalodyFormatError("Malody .mc root must be an object.")
        meta = data.get("meta")
        if not isinstance(meta, dict):
            raise MalodyFormatError("Malody .mc meta must be an object.")
        mode = _integer(meta.get("mode", -1), "meta.mode")
        mode_ext = meta.get("mode_ext")
        if not isinstance(mode_ext, dict):
            raise MalodyFormatError("Malody .mc meta.mode_ext must be an object.")
        key_count = _integer(mode_ext.get("column", 0), "meta.mode_ext.column")
        if mode != 0 or key_count != 4:
            raise MalodyFormatError(
                f"Only Malody Key 4K charts are supported; mode={mode}, columns={key_count}."
            )

        song = meta.get("song")
        if song is not None and not isinstance(song, dict):
            raise MalodyFormatError("Malody .mc meta.song must be an object when present.")
        song = song or {}
        if "bpm" in song and song["bpm"] is not None:
            song_bpm = _finite_number(song["bpm"], "meta.song.bpm")
            if song_bpm < 0:
                raise MalodyFormatError("Malody .mc meta.song.bpm cannot be negative.")
        meta_text = {
            "title": _optional_text(song.get("title", ""), "meta.song.title"),
            "artist": _optional_text(song.get("artist", ""), "meta.song.artist"),
            "creator": _optional_text(meta.get("creator", ""), "meta.creator"),
            "version": _optional_text(meta.get("version", ""), "meta.version"),
        }

        timing_points, _ = _beat_times(data)
        osu_timing_points = [
            {"offset_ms": float(offset), "bpm": float(bpm)}
            for _, bpm, offset in timing_points
        ]
        note_data = data.get("note")
        if note_data is None:
            note_data = []
        if not isinstance(note_data, list):
            raise MalodyFormatError("Malody .mc note must be an array when present.")
        notes: list[dict[str, Any]] = []
        for position, item in enumerate(note_data):
            if not isinstance(item, dict):
                raise MalodyFormatError(f"Malody .mc note[{position}] must be an object.")
            note_type = _integer(item.get("type", 0), f"note[{position}].type")
            if note_type not in _NOTE_TYPES:
                raise MalodyFormatError(f"Malody .mc note[{position}] has an unsupported note type.")
            if note_type == 1:
                continue
            lane = _integer(item.get("column", -1), f"note[{position}].column")
            if lane < 0 or lane >= 4:
                raise MalodyFormatError(f"Malody note has invalid 4K lane {lane}.")
            beat = _beat_value(item.get("beat"), f"note[{position}].beat")
            start_ms = _offset_at_beat(beat, timing_points)
            end_beat = _optional_beat_value(item.get("endbeat"), f"note[{position}].endbeat")
            end_ms = _offset_at_beat(end_beat, timing_points) if end_beat is not None else start_ms
            if end_ms < start_ms:
                raise MalodyFormatError("Malody hold ends before it starts.")
            notes.append({
                "id": f"mc-{len(notes)}",
                "lane": lane,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "kind": "hold" if end_ms > start_ms else "tap",
                "beat": beat,
                "end_beat": end_beat if end_beat is not None else beat,
                "beat_denominator": _beat_denominator(item.get("beat"), f"note[{position}].beat"),
                "mod_start_offset_ms": int(round(start_ms)),
                "mod_end_offset_ms": int(round(end_ms)),
            })
        notes.sort(key=lambda note: (note["start_ms"], note["lane"], note["id"]))
        for index, note in enumerate(notes):
            note["id"] = f"mc-{index}"
        if not notes:
            raise MalodyFormatError("Malody .mc chart contains no playable notes.")
        chart_hash = hashlib.md5(raw).hexdigest()
        time_zero = _offset_at_beat(0.0, timing_points)
        normalized_notes = [
            {
                **note,
                "start_ms": float(note["start_ms"]) - time_zero,
                "end_ms": float(note["end_ms"]) - time_zero,
            }
            for note in notes
        ]
        if any(
            not math.isfinite(note["start_ms"]) or not math.isfinite(note["end_ms"])
            for note in normalized_notes
        ):
            raise MalodyFormatError("Malody .mc normalized note time is not finite.")
        normalized_timing_points = [
            {
                "offset_ms": float(offset) - time_zero,
                "bpm": float(bpm),
            }
            for _, bpm, offset in timing_points
        ]
        if any(not math.isfinite(point["offset_ms"]) for point in normalized_timing_points):
            raise MalodyFormatError("Malody .mc normalized BPM timeline is not finite.")
        chart = {
            "source": "malody",
            "format": "mc",
            "malody_mode": mode,
            "mode": mode,
            "key_count": key_count,
            "overall_difficulty": 8.0,
            "main_bpm": _main_bpm(data, timing_points, notes),
            "timing_points": normalized_timing_points,
            "classifier_origin_ms": min(float(note["start_ms"]) for note in notes),
            "notes": notes,
            "raw_text": text,
            "path": str(path.resolve()),
            "chart_hash": chart_hash,
            "osu_text": render_osu_chart(normalized_notes, timing_points=normalized_timing_points),
            "meta": meta_text,
        }
        if include_file_fingerprint:
            chart["file_fingerprint"] = hashlib.sha256(raw).hexdigest()
        return chart
    except MalodyFormatError:
        raise
    except (AttributeError, OverflowError, RecursionError, TypeError, ZeroDivisionError) as error:
        raise MalodyFormatError(f"Malody .mc chart has invalid structure or numeric data: {error}") from error
