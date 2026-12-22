from __future__ import annotations

import math
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any


OSU_STABLE_ALIGNMENT_RULE_VERSION = "osu-stable-nomod-input-events-v2"
OSU_STABLE_RULE_SOURCES = (
    "https://raw.githubusercontent.com/YAVSRG/YAVSRG/main/prelude/src/Gameplay/Rulesets/OsuMania.fs",
    "https://raw.githubusercontent.com/YAVSRG/YAVSRG/main/prelude/src/Gameplay/Scoring/GameplayEventProcessor.fs",
    "https://raw.githubusercontent.com/YAVSRG/YAVSRG/main/prelude/src/Gameplay/Scoring/OsuHolds.fs",
    "https://raw.githubusercontent.com/ppy/osu/master/osu.Game.Rulesets.Mania/Scoring/ManiaHitWindows.cs",
)

_NOTE_NORMAL = 1
_NOTE_HOLD_HEAD = 2
_NOTE_HOLD_TAIL = 3


class OsuStableAlignmentError(ValueError):
    pass


@dataclass(frozen=True)
class _CanonicalNote:
    note_id: str
    lane: int
    start_ms: float
    end_ms: float
    kind: str


def _finite_number(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        raise OsuStableAlignmentError(f"{field_name} must be a finite number.")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise OsuStableAlignmentError(f"{field_name} must be a finite number.") from error
    if not math.isfinite(number):
        raise OsuStableAlignmentError(f"{field_name} must be a finite number.")
    return number


def _canonical_notes(chart: dict[str, Any]) -> list[_CanonicalNote]:
    if not isinstance(chart, dict):
        raise OsuStableAlignmentError("Chart must be a parsed chart object.")
    if chart.get("source") not in (None, "osu") or chart.get("mode") != 3 or chart.get("key_count") != 4:
        raise OsuStableAlignmentError("Only osu!mania Mode=3, CircleSize=4 charts can be aligned.")
    od = _finite_number(chart.get("overall_difficulty", 8), "Chart OD")
    if not 0 <= od <= 10:
        raise OsuStableAlignmentError("osu!mania OD must be between 0 and 10.")

    raw_notes = chart.get("notes")
    if not isinstance(raw_notes, list) or not raw_notes:
        raise OsuStableAlignmentError("Chart has no playable notes.")
    notes: list[_CanonicalNote] = []
    ids: set[str] = set()
    for raw_note in raw_notes:
        if not isinstance(raw_note, dict):
            raise OsuStableAlignmentError("Chart contains an invalid note.")
        raw_id = raw_note.get("id")
        if not isinstance(raw_id, (str, int)) or isinstance(raw_id, bool) or not str(raw_id):
            raise OsuStableAlignmentError("Every chart note must have a stable note ID.")
        note_id = str(raw_id)
        if note_id in ids:
            raise OsuStableAlignmentError(f"Chart contains duplicate note ID {note_id!r}.")
        ids.add(note_id)

        lane = raw_note.get("lane")
        if isinstance(lane, bool) or not isinstance(lane, int) or not 0 <= lane < 4:
            raise OsuStableAlignmentError(f"Chart note {note_id!r} has an invalid 4K lane.")
        start_ms = _finite_number(raw_note.get("start_ms"), f"Note {note_id!r} start time")
        end_ms = _finite_number(raw_note.get("end_ms", start_ms), f"Note {note_id!r} end time")
        kind = raw_note.get("kind")
        if kind not in ("tap", "hold"):
            raise OsuStableAlignmentError(f"Chart note {note_id!r} has an unsupported note kind.")
        if (kind == "tap" and end_ms != start_ms) or (kind == "hold" and end_ms <= start_ms):
            raise OsuStableAlignmentError(f"Chart note {note_id!r} has an invalid duration.")
        notes.append(_CanonicalNote(note_id, lane, start_ms, end_ms, kind))
    return sorted(notes, key=lambda note: (note.start_ms, note.lane, note.note_id))


def _baka_index_map(
    canonical_notes: list[_CanonicalNote],
    baka_chart: Any,
) -> tuple[dict[int, tuple[_CanonicalNote, str]], dict[str, _CanonicalNote]]:
    if int(getattr(baka_chart, "column_count", 0) or 0) != 4:
        raise OsuStableAlignmentError("Authorized Baka parser did not return a 4K chart.")
    if hasattr(baka_chart, "to_TimeArray"):
        time_array = list(baka_chart.to_TimeArray())
    else:
        time_array = list(getattr(baka_chart, "note_rows", []) or [])

    heads_by_shape: dict[tuple[int, str, float], deque[_CanonicalNote]] = defaultdict(deque)
    tails_by_shape: dict[tuple[int, float], deque[_CanonicalNote]] = defaultdict(deque)
    for note in canonical_notes:
        heads_by_shape[(note.lane, note.kind, round(note.start_ms, 6))].append(note)
        if note.kind == "hold":
            tails_by_shape[(note.lane, round(note.end_ms, 6))].append(note)

    index_map: dict[int, tuple[_CanonicalNote, str]] = {}
    pending_holds: dict[int, deque[_CanonicalNote]] = {lane: deque() for lane in range(4)}
    matched_heads: set[str] = set()
    matched_tails: set[str] = set()
    note_index = 0
    previous_time = -math.inf
    for raw_time, row in sorted(time_array, key=lambda item: float(item[0])):
        time_ms = _finite_number(raw_time, "Baka chart row time")
        if time_ms < previous_time:
            raise OsuStableAlignmentError("Authorized Baka parser returned unordered chart rows.")
        previous_time = time_ms
        if not isinstance(row, (list, tuple)) or len(row) < 4:
            raise OsuStableAlignmentError("Authorized Baka parser returned an invalid 4K chart row.")

        for lane in range(4):
            raw_kind = row[lane]
            if raw_kind in (None, 0):
                continue
            if isinstance(raw_kind, bool):
                raise OsuStableAlignmentError("Authorized Baka chart contains an invalid note kind.")
            try:
                note_kind = int(raw_kind)
            except (TypeError, ValueError, OverflowError) as error:
                raise OsuStableAlignmentError("Authorized Baka chart contains an invalid note kind.") from error
            if note_kind == _NOTE_NORMAL:
                kind = "tap"
                candidates = heads_by_shape[(lane, kind, round(time_ms, 6))]
                role = "head"
            elif note_kind == _NOTE_HOLD_HEAD:
                kind = "hold"
                candidates = heads_by_shape[(lane, kind, round(time_ms, 6))]
                role = "head"
            elif note_kind == _NOTE_HOLD_TAIL:
                if not pending_holds[lane]:
                    raise OsuStableAlignmentError("Authorized Baka chart contains an unmatched hold tail.")
                note = pending_holds[lane].popleft()
                if not math.isclose(note.end_ms, time_ms, abs_tol=1e-6):
                    raise OsuStableAlignmentError(
                        f"Baka hold tail for {note.note_id!r} disagrees with the canonical chart."
                    )
                tails_by_shape[(lane, round(time_ms, 6))].remove(note)
                index_map[note_index] = (note, "tail")
                matched_tails.add(note.note_id)
                note_index += 1
                continue
            else:
                raise OsuStableAlignmentError(f"Authorized Baka chart contains unsupported note kind {note_kind}.")

            if not candidates:
                raise OsuStableAlignmentError(
                    f"Authorized Baka chart note at {time_ms:g} ms, lane {lane} "
                    "cannot be mapped uniquely to a canonical note."
                )
            note = candidates.popleft()
            if note.note_id in matched_heads:
                raise OsuStableAlignmentError(f"Baka chart repeats canonical note {note.note_id!r}.")
            index_map[note_index] = (note, role)
            matched_heads.add(note.note_id)
            if note.kind == "hold":
                pending_holds[lane].append(note)
            note_index += 1

    expected_heads = {note.note_id for note in canonical_notes}
    expected_tails = {note.note_id for note in canonical_notes if note.kind == "hold"}
    if (
        matched_heads != expected_heads
        or matched_tails != expected_tails
        or any(pending_holds.values())
        or any(tails_by_shape.values())
    ):
        raise OsuStableAlignmentError("Baka parser chart rows do not cover the canonical notes and hold tails.")
    return index_map, {note.note_id: note for note in canonical_notes}


def _head_windows(od: float) -> tuple[int, int, int, int, int, int]:
    return (
        16,
        math.floor(64 - 3 * od),
        math.floor(97 - 3 * od),
        math.floor(127 - 3 * od),
        math.floor(151 - 3 * od),
        math.floor(188 - 3 * od),
    )


def _head_category(note_minus_event_ms: float, windows: tuple[int, int, int, int, int, int]) -> str:
    perfect, great, good, ok, meh, miss = windows
    if -perfect <= note_minus_event_ms <= perfect:
        return "320"
    if -great <= note_minus_event_ms <= great:
        return "300"
    if -good <= note_minus_event_ms <= good:
        return "200"
    if -ok + 1 <= note_minus_event_ms <= ok:
        return "100"
    if -ok + 1 <= note_minus_event_ms <= meh:
        return "50"
    if -ok + 1 <= note_minus_event_ms <= miss:
        return "miss"
    raise OsuStableAlignmentError("A matched head event falls outside the fixed Stable hit windows.")


def _hold_windows(od: float, head: tuple[int, int, int, int, int, int]) -> tuple[float, ...]:
    perfect, great, good, ok, meh, _ = head
    return (
        math.floor(perfect * 1.2) + 0.5,
        math.floor(great * 1.1) + 0.5,
        float(good),
        float(ok),
        float(meh),
        math.floor(43 - od * 3) + 0.5,
        math.floor(103 - od * 3) + 0.5,
    )


def _hold_category(
    head_event_minus_note_ms: float,
    release_event_minus_tail_ms: float,
    overheld: bool,
    dropped: bool,
    missed: bool,
    missed_head: bool,
    windows: tuple[float, ...],
) -> str:
    hold_320, hold_300, hold_200, hold_100, hold_50, overhold_200, overhold_100 = windows
    if missed and missed_head and not overheld:
        return "miss"
    if overheld:
        if abs(head_event_minus_note_ms) < overhold_200:
            return "200"
        if abs(head_event_minus_note_ms) < overhold_100:
            return "100"
        return "50"
    if dropped:
        return "miss" if release_event_minus_tail_ms < -hold_50 else "50"
    if release_event_minus_tail_ms < -hold_50:
        return "miss"
    mean = (abs(release_event_minus_tail_ms) + abs(head_event_minus_note_ms)) * 0.5
    if abs(head_event_minus_note_ms) < hold_320 and mean < hold_320:
        return "320"
    if abs(head_event_minus_note_ms) < hold_300 and mean < hold_300:
        return "300"
    if abs(head_event_minus_note_ms) < hold_200 and mean < hold_200:
        return "200"
    if abs(head_event_minus_note_ms) < hold_100 and mean < hold_100:
        return "100"
    return "50"


def _required_int(event: dict[str, Any], field_name: str, label: str) -> int:
    value = event.get(field_name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise OsuStableAlignmentError(f"Baka {label} event has an invalid {field_name}.")
    return value


def _validate_event_time(event: dict[str, Any], note_time: float, action: str, label: str) -> None:
    event_time = _finite_number(event.get("time"), f"Baka {label} event time")
    if action in {"MISS"}:
        if event_time < note_time:
            raise OsuStableAlignmentError(f"Baka {label} miss precedes its chart object.")
    elif not math.isclose(event_time, note_time, abs_tol=1e-6):
        raise OsuStableAlignmentError(f"Baka {label} event time disagrees with its indexed chart object.")


def _index_events(
    raw_match: dict[str, Any],
    index_map: dict[int, tuple[_CanonicalNote, str]],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    if not isinstance(raw_match, dict):
        raise OsuStableAlignmentError("raw_match must be the raw authorized Baka matcher result.")
    match = raw_match.get("match")
    if not isinstance(match, dict) or match.get("status") != "OK":
        raise OsuStableAlignmentError("Authorized Baka matcher did not return a successful raw match.")
    metadata = match.get("meta")
    if not isinstance(metadata, dict):
        raise OsuStableAlignmentError("Baka raw match is missing timing metadata.")
    chart_time_offset = _finite_number(metadata.get("chart_time_offset"), "Baka chart_time_offset")
    if not math.isclose(chart_time_offset, 0.0, abs_tol=1e-9):
        raise OsuStableAlignmentError("Nonzero Baka chart-time offset is unsupported; no offset is inferred here.")
    events = match.get("matched_events")
    if not isinstance(events, list):
        raise OsuStableAlignmentError("Baka raw match does not contain a matched_events list.")

    heads: dict[str, dict[str, Any]] = {}
    tails: dict[str, dict[str, Any]] = {}
    for event in events:
        if not isinstance(event, dict):
            raise OsuStableAlignmentError("Baka matched_events contains a malformed event.")
        action = str(event.get("action", "")).upper()
        if action == "GHOST_TAP":
            continue
        index = _required_int(event, "notes_map_index", "matched")
        event_index = event.get("index")
        if event_index is not None and (
            isinstance(event_index, bool) or not isinstance(event_index, int) or event_index != index
        ):
            raise OsuStableAlignmentError("Baka event index and notes_map_index disagree.")
        mapped = index_map.get(index)
        if mapped is None:
            raise OsuStableAlignmentError(f"Baka event refers to unknown chart note index {index}.")
        note, role = mapped
        lane = _required_int(event, "column", "matched")
        if lane != note.lane:
            raise OsuStableAlignmentError("Baka event lane disagrees with its indexed canonical note.")
        raw_note_kind = _required_int(event, "note_kind", "matched")

        if role == "head":
            expected_kind = _NOTE_NORMAL if note.kind == "tap" else _NOTE_HOLD_HEAD
            expected_actions = {"HIT", "MISS"} if note.kind == "tap" else {"HOLD_HEAD", "MISS"}
            if raw_note_kind != expected_kind or action not in expected_actions:
                raise OsuStableAlignmentError("Baka head event kind/action disagrees with its canonical note.")
            _validate_event_time(event, note.start_ms, action, "head")
            if note.note_id in heads:
                raise OsuStableAlignmentError(f"Baka matcher returned duplicate head events for {note.note_id!r}.")
            if action == "MISS":
                if event.get("press_time") is not None or event.get("delta") is not None:
                    raise OsuStableAlignmentError("Baka head miss must not contain a fabricated press or delta.")
            else:
                press_time = _finite_number(event.get("press_time"), "Baka head press_time")
                raw_delta = _finite_number(event.get("delta"), "Baka head delta")
                expected_delta = press_time - note.start_ms
                if not math.isclose(raw_delta, expected_delta, abs_tol=1e-6):
                    raise OsuStableAlignmentError("Baka head delta disagrees with its actual press_time.")
                if note.kind == "hold":
                    head_delta = _finite_number(event.get("head_delta"), "Baka hold head_delta")
                    if not math.isclose(head_delta, raw_delta, abs_tol=1e-6):
                        raise OsuStableAlignmentError("Baka hold head_delta disagrees with its matched head.")
            heads[note.note_id] = event
        else:
            if raw_note_kind != _NOTE_HOLD_TAIL or action not in {"RELEASE", "DROP_HOLD", "MISS"}:
                raise OsuStableAlignmentError("Baka tail event kind/action disagrees with its canonical hold.")
            _validate_event_time(event, note.end_ms, action, "tail")
            if note.note_id in tails:
                raise OsuStableAlignmentError(f"Baka matcher returned duplicate tail events for {note.note_id!r}.")
            if action == "MISS":
                if (
                    event.get("release_time") is not None
                    or event.get("delta") is not None
                    or event.get("tail_delta") is not None
                ):
                    raise OsuStableAlignmentError("Baka tail miss must not contain a fabricated release or delta.")
            elif action == "RELEASE" and event.get("release_time") is None:
                raise OsuStableAlignmentError("Baka RELEASE event is missing its actual release_time.")
            elif event.get("release_time") is not None:
                release_time = _finite_number(event.get("release_time"), "Baka tail release_time")
                tail_delta = _finite_number(event.get("tail_delta"), "Baka tail_delta")
                raw_delta = _finite_number(event.get("delta"), "Baka tail delta")
                expected_delta = release_time - note.end_ms
                if not math.isclose(tail_delta, expected_delta, abs_tol=1e-6) or not math.isclose(
                    raw_delta, expected_delta, abs_tol=1e-6
                ):
                    raise OsuStableAlignmentError("Baka tail delta disagrees with its actual release_time.")
            elif event.get("delta") is not None or event.get("tail_delta") is not None:
                raise OsuStableAlignmentError("Baka tail without an actual release must not contain timing deltas.")
            tails[note.note_id] = event

    return heads, tails


def align_osu_stable_replay(chart: dict, replay: dict, raw_match: dict) -> dict:
    if not isinstance(replay, dict):
        raise OsuStableAlignmentError("Replay must be a parsed replay object.")
    notes = _canonical_notes(chart)
    if replay.get("source") not in (None, "osu") or replay.get("mode") != 3:
        raise OsuStableAlignmentError("Only osu!mania replays can be aligned.")
    mods = replay.get("mods")
    if isinstance(mods, bool) or not isinstance(mods, int) or mods != 0:
        raise OsuStableAlignmentError("Only NoMod osu!mania replays are supported.")
    if chart.get("chart_hash") and replay.get("chart_hash"):
        if str(chart["chart_hash"]).casefold() != str(replay["chart_hash"]).casefold():
            raise OsuStableAlignmentError("Replay beatmap MD5 does not match the selected chart.")

    baka_chart = raw_match.get("chart") if isinstance(raw_match, dict) else None
    if baka_chart is None:
        raise OsuStableAlignmentError("raw_match is missing its authorized Baka parser chart.")
    index_map, _ = _baka_index_map(notes, baka_chart)
    heads, tails = _index_events(raw_match, index_map)

    expected_heads = {note.note_id for note in notes}
    expected_tails = {note.note_id for note in notes if note.kind == "hold"}
    if set(heads) != expected_heads:
        raise OsuStableAlignmentError(
            f"Baka matched_events covers {len(heads)} of {len(expected_heads)} canonical note heads."
        )
    if set(tails) != expected_tails:
        raise OsuStableAlignmentError(
            f"Baka matched_events covers {len(tails)} of {len(expected_tails)} canonical hold tails."
        )

    od = _finite_number(chart.get("overall_difficulty", 8), "Chart OD")
    head_windows = _head_windows(od)
    hold_windows = _hold_windows(od, head_windows)
    hold_late_window = head_windows[3] - 1
    hold_early_window = -head_windows[5]
    observations: list[dict[str, Any]] = []
    hold_tails: list[dict[str, Any]] = []

    for note in notes:
        event = heads[note.note_id]
        action = str(event["action"]).upper()
        matched = action != "MISS"
        event_time = _finite_number(event["press_time"], "Baka head press_time") if matched else None
        delta_ms = note.start_ms - event_time if matched else None
        category = _head_category(delta_ms, head_windows) if delta_ms is not None else "miss"
        observations.append({
            "note_id": note.note_id,
            "lane": note.lane,
            "time_ms": note.start_ms,
            "event_time_ms": event_time,
            "delta_ms": delta_ms,
            "kind": "hold_head" if note.kind == "hold" else "tap",
            "matched": matched,
            "category": category,
        })

        if note.kind != "hold":
            continue
        tail_event = tails[note.note_id]
        tail_action = str(tail_event["action"]).upper()
        release_value = tail_event.get("release_time")
        actual_release = release_value is not None
        release_time = _finite_number(release_value, "Baka tail release_time") if actual_release else None
        tail_delta_ms = note.end_ms - release_time if release_time is not None else None
        head_event_minus_note = (
            _finite_number(event.get("delta"), "Baka hold head delta") if matched else float(hold_late_window)
        )
        release_event_minus_tail = (
            release_time - note.end_ms if release_time is not None else float(hold_late_window)
        )
        if release_time is None:
            missed = True
            overheld = matched and tail_action == "DROP_HOLD"
            dropped = False
        elif release_event_minus_tail < hold_early_window:
            missed = True
            overheld = False
            dropped = True
        elif release_event_minus_tail > hold_late_window:
            missed = True
            overheld = True
            dropped = False
        else:
            missed = False
            overheld = False
            dropped = False
        hold_category = _hold_category(
            head_event_minus_note,
            release_event_minus_tail,
            overheld,
            dropped,
            missed,
            not matched,
            hold_windows,
        )
        hold_tails.append({
            "note_id": note.note_id,
            "lane": note.lane,
            "time_ms": note.end_ms,
            "event_time_ms": release_time,
            "delta_ms": tail_delta_ms,
            "kind": "hold_tail",
            "matched": actual_release,
            "category": hold_category,
        })

    return {
        "source": "osu",
        "observations": observations,
        "hold_tails": hold_tails,
        "note_count": len(notes),
        "replay_count": 1,
        "validated": True,
        "validation": "Fixed osu! Stable NoMod rules aligned replay input events to chart notes; saved score counts were not used.",
        "rule_version": OSU_STABLE_ALIGNMENT_RULE_VERSION,
    }
