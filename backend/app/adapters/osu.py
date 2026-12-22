from __future__ import annotations

import hashlib
import lzma
import math
import struct
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

from backend.app.fingerprints import _file_revision_details, file_revision


_OSU_CHART_MD5_CACHE_LIMIT = 256
_OSU_CHART_MD5_CACHE: OrderedDict[tuple[str, tuple[int, int, int, int]], str] = OrderedDict()
_OSU_CHART_MD5_CACHE_LOCK = threading.Lock()


class ReplayFormatError(ValueError):
    pass


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.position = 0

    def take(self, length: int) -> bytes:
        if length < 0 or self.position + length > len(self.data):
            raise ReplayFormatError("Replay ended unexpectedly.")
        value = self.data[self.position:self.position + length]
        self.position += length
        return value

    def byte(self) -> int:
        return self.take(1)[0]

    def integer(self, code: str) -> int:
        size = struct.calcsize(code)
        return struct.unpack(code, self.take(size))[0]

    def osu_string(self) -> str:
        marker = self.byte()
        if marker == 0:
            return ""
        if marker != 0x0B:
            raise ReplayFormatError("Malformed osu! string marker.")
        length = self.uleb128()
        try:
            return self.take(length).decode("utf-8")
        except UnicodeDecodeError as error:
            raise ReplayFormatError("Replay contains an invalid UTF-8 string.") from error

    def uleb128(self) -> int:
        result = 0
        shift = 0
        for _ in range(5):
            byte = self.byte()
            result |= (byte & 0x7F) << shift
            if byte & 0x80 == 0:
                return result
            shift += 7
        raise ReplayFormatError("Malformed osu! variable-length integer.")


def file_md5(path: Path) -> str:
    path = path.resolve(strict=True)
    revision, _, cacheable = _file_revision_details(path)
    cache_key = (str(path), revision)
    if cacheable:
        with _OSU_CHART_MD5_CACHE_LOCK:
            cached = _OSU_CHART_MD5_CACHE.get(cache_key)
            if cached is not None:
                _OSU_CHART_MD5_CACHE.move_to_end(cache_key)
                return cached
    digest = hashlib.md5()
    with path.open("rb") as source:
        while block := source.read(1024 * 1024):
            digest.update(block)
    chart_md5 = digest.hexdigest()
    if cacheable:
        _remember_osu_chart_md5(path, revision, chart_md5)
    return chart_md5


def _remember_osu_chart_md5(
    path: Path,
    revision: tuple[int, int, int, int],
    chart_md5: str,
) -> None:
    if file_revision(path) != revision:
        return
    cache_key = (str(path.resolve()), revision)
    with _OSU_CHART_MD5_CACHE_LOCK:
        _OSU_CHART_MD5_CACHE[cache_key] = chart_md5
        _OSU_CHART_MD5_CACHE.move_to_end(cache_key)
        while len(_OSU_CHART_MD5_CACHE) > _OSU_CHART_MD5_CACHE_LIMIT:
            _OSU_CHART_MD5_CACHE.popitem(last=False)


def _canonicalize_hitobjects(chart_text: str, sorted_object_lines: list[str]) -> str:
    lines = chart_text.splitlines()
    output: list[str] = []
    section = ""
    replaced = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip()
            output.append(line)
            if section == "HitObjects":
                output.extend(sorted_object_lines)
                replaced = True
            continue
        if section == "HitObjects":
            continue
        output.append(line)
    return "\n".join(output) if replaced else chart_text


def parse_osu_chart_text(chart_text: str) -> dict[str, Any]:
    section = ""
    fields: dict[str, str] = {}
    object_lines: list[str] = []
    timing_lines: list[str] = []
    for raw_line in chart_text.lstrip("\ufeff").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("//"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if section == "HitObjects":
            object_lines.append(line)
        elif section == "TimingPoints":
            timing_lines.append(line)
        elif section in {"General", "Difficulty"} and ":" in line:
            key, value = line.split(":", 1)
            fields[f"{section}.{key.strip()}"] = value.strip()

    try:
        mode = int(fields.get("General.Mode", "-1"))
        circle_size = float(fields.get("Difficulty.CircleSize", "0"))
        overall_difficulty = float(fields.get("Difficulty.OverallDifficulty", "8"))
    except ValueError as error:
        raise ReplayFormatError("osu! chart has invalid mode, key count, or OD.") from error
    if mode != 3:
        raise ReplayFormatError(f"Only osu!mania charts are supported; Mode={mode}.")
    if not math.isfinite(circle_size) or not circle_size.is_integer():
        raise ReplayFormatError("osu! chart CircleSize must be an integer.")
    key_count = int(circle_size)
    if key_count != 4:
        raise ReplayFormatError(f"Only 4K osu!mania charts are supported; CircleSize={key_count}.")
    if not math.isfinite(overall_difficulty):
        raise ReplayFormatError("osu! chart OD must be finite.")

    notes: list[dict[str, Any]] = []
    sortable_object_lines: list[tuple[float, int, int, str]] = []
    for line_number, line in enumerate(object_lines, start=1):
        columns = line.split(",")
        if len(columns) < 5:
            raise ReplayFormatError(f"Invalid HitObject at line {line_number}.")
        try:
            x = float(columns[0])
            start_ms = float(columns[2])
            object_type = int(columns[3])
        except ValueError as error:
            raise ReplayFormatError(f"Invalid HitObject values at line {line_number}.") from error
        if not math.isfinite(x) or x < 0 or x >= 512:
            raise ReplayFormatError(f"HitObject lane x is outside the 4K playfield at line {line_number}.")
        if not math.isfinite(start_ms):
            raise ReplayFormatError(f"HitObject start time must be finite at line {line_number}.")
        combo_skip_flags = 16 | 32 | 64
        allowed_type_flags = 1 | 4 | combo_skip_flags | 128
        if (
            object_type < 0
            or object_type & ~allowed_type_flags
            or bool(object_type & 1) == bool(object_type & 128)
            or (object_type & combo_skip_flags and not object_type & 4)
        ):
            raise ReplayFormatError(
                f"Unsupported osu!mania HitObject type {object_type} at line {line_number}."
            )
        is_hold = bool(object_type & 128)
        end_ms = start_ms
        if is_hold:
            hold_data = columns[5].split(":", 1)[0] if len(columns) > 5 else ""
            try:
                end_ms = float(hold_data)
            except ValueError as error:
                raise ReplayFormatError(f"Invalid hold end time at line {line_number}.") from error
            if not math.isfinite(end_ms):
                raise ReplayFormatError(f"Hold end time must be finite at line {line_number}.")
            if end_ms < start_ms:
                raise ReplayFormatError(f"Hold ends before it starts at line {line_number}.")
        lane = int(x * 4 / 512)
        notes.append({
            "id": f"osu-{len(notes)}",
            "lane": lane,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "kind": "hold" if is_hold else "tap",
            "object_type": object_type,
        })
        sortable_object_lines.append((start_ms, lane, len(sortable_object_lines), line))
    notes.sort(key=lambda note: (note["start_ms"], note["lane"]))
    normalized_hitobjects = [line for _, _, _, line in sorted(sortable_object_lines)]
    canonical_osu_text = _canonicalize_hitobjects(chart_text, normalized_hitobjects)
    for index, note in enumerate(notes):
        note["id"] = f"osu-{index}"
    if not notes:
        raise ReplayFormatError("osu!mania chart contains no playable notes.")
    timing_points = []
    for line in timing_lines:
        columns = line.split(",")
        if len(columns) < 7:
            continue
        try:
            offset_ms = float(columns[0])
            beat_length = float(columns[1])
            uninherited = int(columns[6])
        except ValueError as error:
            raise ReplayFormatError("osu! chart contains an invalid timing point.") from error
        if uninherited == 1 and beat_length > 0 and math.isfinite(offset_ms) and math.isfinite(beat_length):
            timing_points.append({"offset_ms": offset_ms, "bpm": 60000.0 / beat_length})
    timing_points.sort(key=lambda point: point["offset_ms"])
    if not timing_points:
        timing_points = [{"offset_ms": 0.0, "bpm": 120.0}]

    return {
        "source": "osu",
        "mode": mode,
        "key_count": key_count,
        "overall_difficulty": overall_difficulty,
        "timing_points": timing_points,
        "notes": notes,
        "raw_text": chart_text,
        "osu_text": canonical_osu_text,
        "classifier_origin_ms": min(float(note["start_ms"]) for note in notes),
    }


def parse_osu_chart(path: Path, *, include_file_fingerprint: bool = True) -> dict[str, Any]:
    revision, _, cacheable = _file_revision_details(path)
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ReplayFormatError("osu! chart is not valid UTF-8.") from error
    chart = parse_osu_chart_text(text)
    chart.update({
        "path": str(path.resolve()),
        "chart_hash": hashlib.md5(raw).hexdigest(),
    })
    if cacheable:
        _remember_osu_chart_md5(path, revision, chart["chart_hash"])
    if include_file_fingerprint:
        chart["file_fingerprint"] = hashlib.sha256(raw).hexdigest()
    return chart


def _parse_replay_frames(compressed: bytes) -> list[dict[str, Any]]:
    if not compressed:
        return []
    try:
        replay_text = lzma.decompress(compressed, format=lzma.FORMAT_AUTO).decode("utf-8")
    except (lzma.LZMAError, UnicodeDecodeError) as error:
        raise ReplayFormatError("Could not decompress osu! replay frames.") from error

    frames: list[dict[str, Any]] = []
    elapsed_ms = 0
    previous_key_mask = 0
    for record in replay_text.split(","):
        if not record:
            continue
        parts = record.split("|")
        if len(parts) != 4:
            raise ReplayFormatError("Malformed osu! replay frame.")
        try:
            delta = int(parts[0])
            x = float(parts[1])
            y = float(parts[2])
            replay_keys = int(parts[3])
            key_mask = int(x)
        except (ValueError, OverflowError) as error:
            raise ReplayFormatError("Replay frame contains invalid numeric values.") from error
        if delta == -12345:
            break
        elapsed_ms += delta
        pressed = key_mask & ~previous_key_mask
        released = previous_key_mask & ~key_mask
        frames.append({
            "time_ms": elapsed_ms,
            "x": x,
            "y": y,
            "keys": key_mask,
            "replay_keys": replay_keys,
            "pressed": pressed,
            "released": released,
        })
        previous_key_mask = key_mask
    return frames


def parse_osr(path: Path, *, include_file_fingerprint: bool = True) -> dict[str, Any]:
    data = path.read_bytes()
    reader = _Reader(data)
    mode = reader.byte()
    game_version = reader.integer("<i")
    chart_hash = reader.osu_string().lower()
    player_name = reader.osu_string()
    replay_hash = reader.osu_string()
    judgement_counts = [reader.integer("<h") for _ in range(6)]
    score = reader.integer("<i")
    max_combo = reader.integer("<h")
    perfect = bool(reader.byte())
    mods = reader.integer("<i")
    life_graph = reader.osu_string()
    timestamp_ticks = reader.integer("<Q")
    compressed_length = reader.integer("<i")
    if compressed_length < 0 or compressed_length > len(data) - reader.position:
        raise ReplayFormatError("Invalid compressed replay length.")
    compressed = reader.take(compressed_length)
    score_id = reader.integer("<q") if len(data) - reader.position >= 8 else None
    if mode != 3:
        raise ReplayFormatError(f"Only osu!mania replays are supported; mode={mode}.")
    if len(chart_hash) != 32:
        raise ReplayFormatError("osu! replay does not contain a valid beatmap MD5.")
    frames = _parse_replay_frames(compressed)
    replay = {
        "source": "osu",
        "format": "osr",
        "mode": mode,
        "game_version": game_version,
        "chart_hash": chart_hash,
        "player_name": player_name,
        "player_key": f"osu:{player_name.casefold()}",
        "replay_hash": replay_hash,
        "judgement_counts": judgement_counts,
        "score": score,
        "max_combo": max_combo,
        "perfect": perfect,
        "mods": mods,
        "life_graph": life_graph,
        "timestamp_ticks": timestamp_ticks,
        "score_id": score_id,
        "frames": frames,
        "path": str(path.resolve()),
    }
    if include_file_fingerprint:
        replay["file_fingerprint"] = hashlib.sha256(data).hexdigest()
    return replay


def render_osu_chart(
    notes: list[dict[str, Any]],
    overall_difficulty: float = 8.0,
    timing_points: list[dict[str, float]] | None = None,
) -> str:
    hit_objects = []
    for note in notes:
        lane = int(note["lane"])
        x = 64 + 128 * lane
        raw_start_ms = float(note["start_ms"])
        raw_end_ms = float(note.get("end_ms", raw_start_ms))
        start_ms = round(raw_start_ms)
        if note.get("kind") == "hold" or raw_end_ms > raw_start_ms:
            if raw_end_ms <= raw_start_ms:
                raise ReplayFormatError("Hold end time must be greater than its start time.")
            end_ms = round(float(note["end_ms"]))
            if end_ms <= start_ms:
                end_ms = start_ms + 1
            object_type = 128
            params = f"{end_ms}:0:0:0:0:"
        else:
            object_type = 1
            params = ""
        hit_objects.append(f"{x},192,{start_ms},{object_type},0,{params}")
    timing_lines = []
    points = timing_points or [{"offset_ms": 0.0, "bpm": 120.0}]
    for timing_point in points:
        offset_ms = float(timing_point["offset_ms"])
        bpm = float(timing_point["bpm"])
        if not math.isfinite(offset_ms) or not math.isfinite(bpm) or bpm <= 0:
            raise ReplayFormatError("Timing points contain an invalid offset or BPM.")
        timing_lines.append(f"{offset_ms:.6f},{60000.0 / bpm:.9f},4,2,0,100,1,0")
    return "\n".join([
        "osu file format v14",
        "",
        "[General]",
        "Mode:3",
        "",
        "[Difficulty]",
        "CircleSize:4",
        f"OverallDifficulty:{overall_difficulty}",
        "",
        "[TimingPoints]",
        *timing_lines,
        "",
        "[HitObjects]",
        *hit_objects,
        "",
    ])
