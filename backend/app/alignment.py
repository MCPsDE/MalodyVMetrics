from __future__ import annotations

import math
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.app.baka_toolkit import BakaToolkit, BakaToolkitError
from backend.app.mods import MALODY_INPUT_COMPATIBLE_MODS, MALODY_MRV_INPUT_COMPATIBLE_MODS

_OSU_NOTE_NORMAL = 1
_OSU_NOTE_HOLD_HEAD = 2
_OSU_NOTE_HOLD_TAIL = 3
MALODY_INPUT_MATCH_WINDOW_MS = 200
MALODY_ALIGNMENT_RULE_VERSION = "malody-input-events-baka-200ms-v8-mod-transforms"
OSU_ALIGNMENT_RULE_VERSION = "osu-input-events-baka-matcher-v2"


class ReplayAlignmentError(ValueError):
    pass


def _malody_lane(lane: Any) -> int:
    try:
        value = int(lane)
    except (TypeError, ValueError) as error:
        raise ReplayAlignmentError("Malody 回放或谱面包含无效轨道索引。") from error
    if isinstance(lane, bool) or str(value) != str(lane).strip() or value < 0 or value >= 4:
        raise ReplayAlignmentError(f"Malody 回放或谱面包含无效 4K 轨道索引 {value}。")
    return value


@dataclass(frozen=True, slots=True)
class _MalodyNote:
    note_id: str
    lane: int
    start_ms: float
    end_ms: float
    hold: bool

    def observation(
        self,
        kind: str,
        category: str,
        event_time_ms: int | None,
    ) -> dict[str, Any]:
        raw_time_ms = self.end_ms if kind == "hold_tail" else self.start_ms
        time_ms = float(round(raw_time_ms))
        return {
            "note_id": self.note_id,
            "lane": self.lane,
            "time_ms": time_ms,
            "event_time_ms": event_time_ms,
            "delta_ms": time_ms - event_time_ms if event_time_ms is not None else None,
            "kind": kind,
            "matched": event_time_ms is not None,
            "category": category,
        }


def _malody_lane_queues(
    chart: dict[str, Any],
    flip: bool,
    lane_mapping: list[int] | None = None,
) -> list[deque[_MalodyNote]]:
    notes_by_lane: list[list[_MalodyNote]] = [[], [], [], []]
    note_ids: set[str] = set()
    for raw_note in chart.get("notes") or []:
        note_id = raw_note.get("id")
        if not isinstance(note_id, str) or not note_id.strip() or note_id in note_ids:
            raise ReplayAlignmentError("Malody 谱面的 note ID 缺失或重复。")
        note_ids.add(note_id)
        lane = _malody_lane(raw_note.get("lane"))
        kind = raw_note.get("kind")
        if kind not in {"tap", "hold"}:
            raise ReplayAlignmentError(f"Malody note {note_id} 类型无法对齐。")
        start_ms = float(raw_note["start_ms"])
        end_ms = float(raw_note.get("end_ms", start_ms))
        if not (
            math.isfinite(start_ms)
            and math.isfinite(end_ms)
            and end_ms >= start_ms
            and (kind != "hold" or end_ms > start_ms)
        ):
            raise ReplayAlignmentError(f"Malody note {note_id} 的起止时间无效。")
        mapped_lane = lane_mapping[lane] if lane_mapping is not None else 3 - lane if flip else lane
        notes_by_lane[mapped_lane].append(
            _MalodyNote(note_id, lane, start_ms, end_ms, kind == "hold")
        )

    if not note_ids:
        raise ReplayAlignmentError("Malody 谱面没有可对齐的 note。")
    for lane, notes in enumerate(notes_by_lane):
        notes.sort(key=lambda note: note.start_ms)
        if any(left.start_ms == right.start_ms for left, right in zip(notes, notes[1:])):
            raise ReplayAlignmentError(f"Malody 轨道 {lane} 含有同起点音符，无法保证输入事件映射。")
    return [deque(notes) for notes in notes_by_lane]


def _overlapping_malody_holds(notes: deque[_MalodyNote]) -> set[str]:
    overlapping: set[str] = set()
    longest: _MalodyNote | None = None
    for note in notes:
        if not note.hold:
            continue
        if longest is not None and note.start_ms < longest.end_ms:
            overlapping.update((longest.note_id, note.note_id))
        if longest is None or note.end_ms > longest.end_ms:
            longest = note
    return overlapping


@dataclass(frozen=True, slots=True)
class _MalodyInputEvent:
    time_ms: int
    order: int
    lane: int
    down: bool


def _malody_input_events(
    records: list[dict[str, Any]],
    *,
    legacy_key_to_lane: dict[int, int] | None = None,
) -> tuple[list[_MalodyInputEvent], int]:
    events: list[_MalodyInputEvent] = []
    raw_input_count = 0
    for record_position, record in enumerate(records):
        try:
            time_ms = int(record.get("time", 0))
        except (TypeError, ValueError) as error:
            raise ReplayAlignmentError("Malody 回放包含无效输入时间。") from error
        for cell_position, cell in enumerate(record.get("cells") or []):
            kind = cell.get("kind")
            if kind in {"key_down", "key_up", "input_down", "input_up"}:
                raw_input_count += 1
            if legacy_key_to_lane is None and kind in {"indexed_down", "indexed_up"}:
                lane = _malody_lane(cell.get("value"))
                events.append(_MalodyInputEvent(
                    time_ms,
                    record_position * 1_000_000 + cell_position,
                    lane,
                    kind == "indexed_down",
                ))
            elif legacy_key_to_lane is not None and kind in {"input_down", "input_up"}:
                try:
                    lane = legacy_key_to_lane[int(cell.get("value"))]
                except (KeyError, TypeError, ValueError) as error:
                    raise ReplayAlignmentError("旧 .mr 存在未映射到 4K 轨道的按键码。") from error
                events.append(_MalodyInputEvent(
                    time_ms,
                    record_position * 1_000_000 + cell_position,
                    lane,
                    kind == "input_down",
                ))
            elif legacy_key_to_lane is not None and kind not in {"score", "input_down", "input_up"}:
                raise ReplayAlignmentError(f"旧 .mr 包含无法解释的按键记录类型 {kind!r}。")
    events.sort(key=lambda event: (event.time_ms, event.order))
    return events, raw_input_count


def _malody_luck_lane_mapping(replay: dict[str, Any], mods: list[str]) -> list[int] | None:
    if "Luck" not in mods:
        return None
    if "Flip" in mods:
        raise ReplayAlignmentError("Luck 与 Flip 在 Malody Key 中互斥，无法解释该 Mod 组合。")
    if "Invert" in mods:
        raise ReplayAlignmentError("Luck 与 Invert 在 Malody Key 中互斥，无法解释该 Mod 组合。")
    if replay.get("has_random_seed") is not True:
        raise ReplayAlignmentError("Luck 回放缺少随机种子，无法还原轨道重排。")
    seed = replay.get("random_seed")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ReplayAlignmentError("Luck 回放随机种子无效，无法还原轨道重排。")
    return _malody_shuffle_lanes(seed)


def _malody_shuffle_lanes(seed: int) -> list[int]:
    import ctypes

    random = _DotNetRandom(ctypes.c_int32(seed).value)
    mapping = list(range(4))
    for index in range(4):
        swap_index = random.next(index + 1)
        mapping[index], mapping[swap_index] = mapping[swap_index], mapping[index]
    return mapping


class _DotNetRandom:
    def __init__(self, seed: int) -> None:
        self._big = 2_147_483_647
        self._seed_array = [0] * 56
        subtraction = self._big if seed == -2_147_483_648 else abs(seed)
        mj = 161_803_398 - subtraction
        if mj < 0:
            mj += self._big
        self._seed_array[55] = mj
        mk = 1
        for index in range(1, 55):
            position = 21 * index % 55
            self._seed_array[position] = mk
            mk = mj - mk
            if mk < 0:
                mk += self._big
            mj = self._seed_array[position]
        for _ in range(4):
            for index in range(1, 56):
                self._seed_array[index] -= self._seed_array[1 + (index + 30) % 55]
                if self._seed_array[index] < 0:
                    self._seed_array[index] += self._big
        self._inext = 0
        self._inextp = 21

    def _sample(self) -> float:
        self._inext += 1
        if self._inext >= 56:
            self._inext = 1
        self._inextp += 1
        if self._inextp >= 56:
            self._inextp = 1
        value = self._seed_array[self._inext] - self._seed_array[self._inextp]
        if value == self._big:
            value -= 1
        if value < 0:
            value += self._big
        self._seed_array[self._inext] = value
        return value * (1.0 / self._big)

    def next(self, maximum: int) -> int:
        return int(self._sample() * maximum)


def _align_malody_input_events(
    chart: dict[str, Any],
    events: list[_MalodyInputEvent],
    *,
    flip: bool,
    lane_mapping: list[int] | None = None,
    raw_input_count: int = 0,
    identity_source: str = "replay",
    manual_confirmation: dict[str, Any] | None = None,
    unscorable_hold_tail_reason: str | None = None,
) -> dict[str, Any]:
    queues = _malody_lane_queues(chart, flip, lane_mapping)
    events_by_lane: list[list[_MalodyInputEvent]] = [[], [], [], []]
    for event in events:
        events_by_lane[event.lane].append(event)

    head_events: dict[str, _MalodyInputEvent] = {}
    for lane, queue in enumerate(queues):
        downs = [event for event in events_by_lane[lane] if event.down]
        event_position = 0
        for note in queue:
            start_ms = round(note.start_ms)
            while (
                event_position < len(downs)
                and downs[event_position].time_ms < start_ms - MALODY_INPUT_MATCH_WINDOW_MS
            ):
                event_position += 1
            if (
                event_position < len(downs)
                and downs[event_position].time_ms <= start_ms + MALODY_INPUT_MATCH_WINDOW_MS
            ):
                head_events[note.note_id] = downs[event_position]
                event_position += 1

    all_notes = [note for queue in queues for note in queue]
    all_notes.sort(key=lambda note: (note.start_ms, note.lane, note.note_id))
    observations = [
        note.observation(
            "hold_head" if note.hold else "tap",
            "hit" if note.note_id in head_events else "miss",
            head_events[note.note_id].time_ms if note.note_id in head_events else None,
        )
        for note in all_notes
    ]

    overlapping_holds = set().union(*map(_overlapping_malody_holds, queues))
    head_note_by_event_order = {
        event.order: note_id
        for note_id, event in head_events.items()
    }
    notes_by_id = {note.note_id: note for note in all_notes}
    release_events: dict[str, _MalodyInputEvent] = {}
    for lane_events in events_by_lane:
        active_note_id: str | None = None
        is_pressed = False
        for event in lane_events:
            if event.down:
                if is_pressed:
                    active_note_id = None
                else:
                    active_note_id = head_note_by_event_order.get(event.order)
                is_pressed = True
                continue
            if is_pressed and active_note_id is not None:
                active_note = notes_by_id[active_note_id]
                if active_note.hold and active_note_id not in overlapping_holds:
                    release_events[active_note_id] = event
            active_note_id = None
            is_pressed = False

    hold_tails = []
    for note in all_notes:
        if not note.hold:
            continue
        if unscorable_hold_tail_reason is not None:
            hold_tails.append({
                **note.observation("hold_tail", "not_recorded", None),
                "scorable": False,
                "missing_reason": unscorable_hold_tail_reason,
            })
            continue
        head_event = head_events.get(note.note_id)
        if head_event is None:
            missing_reason = "hold_head_missed"
            release_event = None
        elif note.note_id in overlapping_holds:
            missing_reason = "overlapping_same_lane_holds"
            release_event = None
        else:
            release_event = release_events.get(note.note_id)
            if release_event is None:
                missing_reason = "no_indexed_up"
            else:
                missing_reason = None

        if release_event is None:
            hold_tails.append({
                **note.observation(
                    "hold_tail",
                    "missed_head" if missing_reason == "hold_head_missed" else "not_recorded",
                    None,
                ),
                "scorable": False,
                "missing_reason": missing_reason,
            })
        else:
            hold_tails.append({
                **note.observation(
                    "hold_tail",
                    "release_early"
                    if release_event.time_ms < round(note.end_ms) else "release",
                    release_event.time_ms,
                ),
                "scorable": True,
                "tail_evidence": "indexed_up",
            })

    result = {
        "source": "malody",
        "observations": observations,
        "hold_tails": hold_tails,
        "missing_hold_tails": [tail for tail in hold_tails if not tail["scorable"]],
        "note_count": len(all_notes),
        "replay_count": 1,
        "non_authoritative_raw_input_count": raw_input_count,
        "input_match_window_ms": MALODY_INPUT_MATCH_WINDOW_MS,
        "validated": True,
        "validation": "逐轨按顺序从 indexed 按下/抬起事件重建 timing；不读取回放保存的判定结果、判窗或成绩汇总。",
        "identity_source": identity_source,
    }
    if manual_confirmation is not None:
        result["manual_confirmation"] = manual_confirmation
    return result


def align_malody_key_replay(
    chart: dict[str, Any],
    replay: dict[str, Any],
    *,
    mod_transforms: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if replay.get("format") != "mrv":
        raise ReplayAlignmentError("只有新版 .mrv 可自动对齐；旧 .mr 需要人工确认归属与轨道映射。")
    if replay.get("mode") != 0:
        raise ReplayAlignmentError("回放不是 Malody Key 模式。")
    is_malody_key_chart = chart.get("source") == "malody" and chart.get("mode") == 0
    is_imported_osu_mania_chart = chart.get("source") == "osu" and chart.get("mode") == 3
    if chart.get("key_count") != 4 or not (is_malody_key_chart or is_imported_osu_mania_chart):
        raise ReplayAlignmentError("谱面不是 Malody 4K Key 模式。")
    mods = replay.get("mods") or []
    if set(mods) - MALODY_MRV_INPUT_COMPATIBLE_MODS - {"Luck", "Less", "Thumb"}:
        raise ReplayAlignmentError("当前不支持会改变 Malody note 时间或轨道的 Mod。")
    transforms = mod_transforms or {}
    transformed_chart = transforms.get("chart_transformed") is True
    lane_mapping = transforms.get("lane_mapping")
    if set(mods) & {"Less", "Thumb"} and not transformed_chart:
        raise ReplayAlignmentError("Less/Thumb 对齐需要先转换为实际游玩谱面。")
    if lane_mapping is not None and (
        not isinstance(lane_mapping, list)
        or len(lane_mapping) != 4
        or set(lane_mapping) != {0, 1, 2, 3}
    ):
        raise ReplayAlignmentError("Malody Mod 轨道映射无效。")
    if "Luck" in mods:
        expected_mapping = _malody_luck_lane_mapping(replay, mods)
        if transformed_chart:
            if transforms.get("source_lane_mapping") != expected_mapping:
                raise ReplayAlignmentError("Luck 轨道映射与回放随机种子不一致。")
        else:
            lane_mapping = expected_mapping
    flip_applied = "Flip" in mods and not transformed_chart and "Luck" not in mods

    records = sorted(
        enumerate(replay.get("records") or []),
        key=lambda item: (int(item[1].get("time", 0)), int(item[1].get("index", item[0]))),
    )
    ordered_records = [record for _, record in records]
    events, raw_input_count = _malody_input_events(ordered_records)
    input_kinds = {
        cell.get("kind")
        for record in ordered_records
        for cell in record.get("cells") or []
    }
    if {"key_down", "key_up"} & input_kinds and not {"indexed_down", "indexed_up"} & input_kinds:
        raise ReplayAlignmentError("该 .mrv 只有原始键码，没有可用于对齐的 indexed lane 输入。")
    transformed_hold_mods = [mod for mod in ("Taps", "Holds") if mod in mods]
    unscorable_hold_tail_reason = None
    if transformed_hold_mods:
        transformed_mod_names = "_and_".join(mod.casefold() for mod in transformed_hold_mods)
        unscorable_hold_tail_reason = f"unreliable_under_{transformed_mod_names}_mod"
    return _align_malody_input_events(
        chart,
        events,
        flip=flip_applied,
        lane_mapping=None if transformed_chart else lane_mapping,
        raw_input_count=raw_input_count,
        unscorable_hold_tail_reason=unscorable_hold_tail_reason,
    )


def align_malody_legacy_replay(
    chart: dict[str, Any],
    replay: dict[str, Any],
) -> dict[str, Any]:
    confirmation = replay.get("legacy_confirmation")
    if replay.get("format") != "mr" or not isinstance(confirmation, dict):
        raise ReplayAlignmentError("旧 .mr 必须先人工确认玩家身份、Mod 与轨道按键映射。")
    is_malody_key_chart = chart.get("source") == "malody" and chart.get("mode") == 0
    is_imported_osu_mania_chart = chart.get("source") == "osu" and chart.get("mode") == 3
    if (
        replay.get("mode") != 0
        or chart.get("key_count") != 4
        or not (is_malody_key_chart or is_imported_osu_mania_chart)
    ):
        raise ReplayAlignmentError("旧 .mr 仅支持 Malody Key 4K。")
    confirmation_error = _legacy_confirmation_error(replay, confirmation)
    if confirmation_error:
        raise ReplayAlignmentError(confirmation_error)
    if any(note.get("kind") == "hold" for note in chart.get("notes", [])):
        raise ReplayAlignmentError("旧 .mr 不含逐 note 尾判记录；包含 LN 的谱面拒绝计分。")

    key_to_lane = {int(key): int(lane) for key, lane in confirmation["key_to_lane"].items()}
    if len(key_to_lane) != 4 or set(key_to_lane.values()) != {0, 1, 2, 3}:
        raise ReplayAlignmentError("旧 .mr 按键轨道映射不是唯一的完整 4K 映射。")
    flip = "Flip" in (replay.get("mods") or [])
    if any(note.get("kind") != "tap" for note in chart.get("notes", [])):
        raise ReplayAlignmentError("旧 .mr 自动对齐目前仅接受全单键谱面。")

    records = sorted(
        enumerate(replay.get("records") or []),
        key=lambda item: (int(item[1].get("time", 0)), int(item[1].get("index", item[0]))),
    )
    events, raw_input_count = _malody_input_events(
        [record for _, record in records],
        legacy_key_to_lane=key_to_lane,
    )
    if not events:
        raise ReplayAlignmentError("旧 .mr 没有可用于重建的 Key 按键事件。")
    mods = replay.get("mods") or []
    if set(mods) - MALODY_INPUT_COMPATIBLE_MODS:
        raise ReplayAlignmentError("当前不支持会改变 Malody note 时间或轨道的 Mod。")
    if set(mods) & {"Luck", "Less", "Thumb"}:
        raise ReplayAlignmentError("旧 .mr 的 Luck/Less/Thumb 变换尚未可靠复原。")
    return _align_malody_input_events(
        chart,
        events,
        flip=flip,
        raw_input_count=raw_input_count,
        identity_source="manual",
        manual_confirmation=confirmation,
    )


def _legacy_confirmation_error(
    replay: dict[str, Any],
    confirmation: dict[str, Any],
) -> str | None:
    if not isinstance(replay.get("player_name"), str) or not replay["player_name"].strip():
        return "旧 .mr 必须人工填写玩家名称。"
    if confirmation.get("file_sha256") != replay.get("file_fingerprint"):
        return "旧 .mr 人工确认未绑定当前回放文件指纹。"
    if confirmation.get("identity_confirmed") is not True:
        return "旧 .mr 玩家身份尚未人工确认。"
    if confirmation.get("mods_confirmed") is not True:
        return "旧 .mr Mod 条件尚未人工确认。"
    return None


def align_osu_replay(
    chart_path: str,
    replay_path: str,
    toolkit: BakaToolkit,
    canonical_chart: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        aligned = toolkit.align_osu_replay(
            chart_path=Path(chart_path),
            replay_path=Path(replay_path),
        )
    except BakaToolkitError as error:
        raise ReplayAlignmentError(str(error)) from error

    chart = aligned["chart"]
    chart_notes, head_entries, tail_entries = _osu_chart_notes(chart)
    if not chart_notes:
        raise ReplayAlignmentError("osu! chart has no alignable notes.")
    if canonical_chart is not None:
        canonical_by_key: dict[tuple[int, int, int, str], list[dict[str, Any]]] = defaultdict(list)
        canonical_notes = canonical_chart.get("notes", [])
        for note in canonical_notes:
            start_ms = float(int(float(note["start_ms"])))
            raw_end_ms = float(int(float(note.get("end_ms", start_ms))))
            end_ms = max(start_ms + 1.0, raw_end_ms) if note["kind"] == "hold" else start_ms
            key = (
                int(note["lane"]),
                round(start_ms),
                round(end_ms),
                str(note["kind"]),
            )
            canonical_by_key[key].append(note)
        for note in chart_notes:
            key = (
                int(note["lane"]),
                round(float(note["start_ms"])),
                round(float(note.get("end_ms", note["start_ms"]))),
                str(note["kind"]),
            )
            matches = canonical_by_key.get(key, [])
            if not matches:
                raise ReplayAlignmentError("Baka osu! parser and canonical chart parser disagree on note data.")
            note["id"] = str(matches.pop(0)["id"])
        if any(matches for matches in canonical_by_key.values()):
            raise ReplayAlignmentError("Canonical osu! chart contains notes not returned by the Baka parser.")
        canonical_ids = [str(note.get("id", "")) for note in canonical_notes]
        if not all(canonical_ids) or len(canonical_ids) != len(set(canonical_ids)):
            raise ReplayAlignmentError("Canonical osu! chart note IDs are missing or duplicated.")
    events = aligned["match"].get("matched_events") or []
    if not isinstance(events, list):
        raise ReplayAlignmentError("Baka matcher returned an invalid event list.")
    observations_by_id: dict[str, dict[str, Any]] = {}
    tails: list[dict[str, Any]] = []
    for event in events:
        action = str(event.get("action", "")).upper()
        try:
            lane = int(event.get("column", -1))
            event_time = float(event.get("time", 0.0))
            note_kind = int(event.get("note_kind", 0))
            notes_map_index = event.get("notes_map_index")
            if notes_map_index is None:
                raise ValueError("missing notes_map_index")
            notes_map_index = int(notes_map_index)
        except (TypeError, ValueError) as error:
            raise ReplayAlignmentError("Baka matcher event is missing a valid note index, lane, or time.") from error
        if not math.isfinite(event_time) or lane < 0 or lane >= 4:
            raise ReplayAlignmentError("Baka matcher event contains invalid timing or lane data.")

        if action in {"HIT", "HOLD_HEAD", "MISS"} and note_kind in {
            _OSU_NOTE_NORMAL,
            _OSU_NOTE_HOLD_HEAD,
        }:
            kind = "tap" if note_kind == _OSU_NOTE_NORMAL else "hold"
            if (kind == "tap" and action == "HOLD_HEAD") or (kind == "hold" and action == "HIT"):
                raise ReplayAlignmentError("Baka matcher event action does not match the osu! note kind.")
            note = head_entries.get(notes_map_index)
            if note is None:
                raise ReplayAlignmentError(
                    "Baka matcher returned a head event that cannot be mapped to a stable chart note."
                )
            if note["lane"] != lane or note["kind"] != kind:
                raise ReplayAlignmentError("Baka matcher head index, lane, and note kind disagree.")
            if action != "MISS" and not math.isclose(event_time, note["start_ms"], abs_tol=1e-6):
                raise ReplayAlignmentError("Baka matcher hit event time disagrees with its indexed chart note.")
            if action == "MISS" and event_time < note["start_ms"]:
                raise ReplayAlignmentError("Baka matcher miss timeout precedes its indexed chart note.")
            if note["id"] in observations_by_id:
                raise ReplayAlignmentError("Baka matcher returned duplicate results for one osu! note head.")
            matched = action != "MISS"
            delta = event.get("delta") if matched else None
            if matched and (
                delta is None
                or not isinstance(delta, (int, float))
                or not math.isfinite(float(delta))
            ):
                raise ReplayAlignmentError("Baka matcher returned a hit without a finite osu! timing delta.")
            observations_by_id[note["id"]] = {
                "note_id": note["id"],
                "lane": note["lane"],
                "time_ms": note["start_ms"],
                "delta_ms": -float(delta) if matched else None,
                "kind": "hold_head" if kind == "hold" else "tap",
                "matched": matched,
                "category": action.lower(),
            }
        if action in {"RELEASE", "DROP_HOLD", "MISS"} and note_kind == _OSU_NOTE_HOLD_TAIL:
            note = tail_entries.get(notes_map_index)
            if note is None:
                raise ReplayAlignmentError(
                    "Baka matcher returned a hold-tail event that cannot be mapped to a stable chart note."
                )
            if note["lane"] != lane:
                raise ReplayAlignmentError("Baka matcher tail index and lane disagree.")
            if action == "RELEASE" and not math.isclose(event_time, note["end_ms"], abs_tol=1e-6):
                raise ReplayAlignmentError("Baka matcher release event time disagrees with its indexed hold tail.")
            if action == "MISS" and event_time < note["end_ms"]:
                raise ReplayAlignmentError("Baka matcher tail miss timeout precedes its indexed hold tail.")
            if any(tail["note_id"] == note["id"] for tail in tails):
                raise ReplayAlignmentError("Baka matcher returned duplicate results for one osu! hold tail.")
            matched = action == "RELEASE"
            delta = event.get("delta") if matched else None
            if matched and (
                delta is None
                or not isinstance(delta, (int, float))
                or not math.isfinite(float(delta))
            ):
                raise ReplayAlignmentError("Baka matcher returned a release without a finite osu! tail delta.")
            tails.append({
                "note_id": note["id"],
                "lane": note["lane"],
                "time_ms": note["end_ms"],
                "delta_ms": -float(delta) if matched else None,
                "kind": "hold_tail",
                "matched": matched,
                "category": action.lower(),
            })
        elif action in {"HIT", "HOLD_HEAD", "MISS"} and note_kind not in {
            _OSU_NOTE_NORMAL,
            _OSU_NOTE_HOLD_HEAD,
            _OSU_NOTE_HOLD_TAIL,
        }:
            raise ReplayAlignmentError(f"Baka matcher returned an unsupported osu! note kind {note_kind}.")
        elif action in {"RELEASE", "DROP_HOLD"} and note_kind != _OSU_NOTE_HOLD_TAIL:
            raise ReplayAlignmentError("Baka matcher returned a hold-tail action for a non-tail note.")

    expected_head_ids = {note["id"] for note in chart_notes}
    if set(observations_by_id) != expected_head_ids:
        raise ReplayAlignmentError(
            f"Baka matcher produced {len(observations_by_id)} note-head results for "
            f"{len(chart_notes)} chart notes."
        )
    expected_tail_ids = {note["id"] for note in chart_notes if note["kind"] == "hold"}
    returned_tail_ids = {tail["note_id"] for tail in tails}
    if len(returned_tail_ids) != len(tails) or returned_tail_ids != expected_tail_ids:
        raise ReplayAlignmentError("Baka matcher did not produce a validated result for every hold tail.")

    return {
        "source": "osu",
        "observations": list(observations_by_id.values()),
        "hold_tails": tails,
        "match_result": aligned["match"],
        "note_count": len(chart_notes),
        "replay_count": 1,
        "validated": True,
        "validation": "Baka Mania matcher 从谱面时序和回放按键事件重建逐 note timing。",
        "algorithm_fingerprint": aligned["algorithm_fingerprint"],
    }


def _osu_chart_notes(
    osu_chart: Any,
) -> tuple[list[dict[str, Any]], dict[int, dict[str, Any]], dict[int, dict[str, Any]]]:
    if hasattr(osu_chart, "to_TimeArray"):
        time_array = list(osu_chart.to_TimeArray())
    else:
        time_array = list(getattr(osu_chart, "note_rows", []) or [])
    key_count = int(getattr(osu_chart, "column_count", 0) or 0)
    if key_count != 4:
        raise ReplayAlignmentError(f"Baka osu! parser returned an invalid key count: {key_count}.")

    notes: list[dict[str, Any]] = []
    head_entries: dict[int, dict[str, Any]] = {}
    tail_entries: dict[int, dict[str, Any]] = {}
    pending_heads: dict[int, list[dict[str, Any]]] = defaultdict(list)
    note_index = 0
    previous_time = -math.inf
    for raw_time, row in sorted(time_array, key=lambda item: float(item[0])):
        time_ms = float(raw_time)
        if not math.isfinite(time_ms) or time_ms < previous_time:
            raise ReplayAlignmentError("Baka osu! parser returned invalid note row timing.")
        previous_time = time_ms
        if not isinstance(row, list) or len(row) < key_count:
            raise ReplayAlignmentError("Baka osu! parser returned an invalid note row.")

        for lane in range(key_count):
            note_kind = int(row[lane] or 0)
            if note_kind == 0:
                continue
            if note_kind == _OSU_NOTE_NORMAL:
                note = {
                    "id": f"osu-{note_index}",
                    "lane": lane,
                    "start_ms": time_ms,
                    "end_ms": time_ms,
                    "kind": "tap",
                }
                notes.append(note)
                head_entries[note_index] = note
                note_index += 1
            elif note_kind == _OSU_NOTE_HOLD_HEAD:
                note = {
                    "id": f"osu-{note_index}",
                    "lane": lane,
                    "start_ms": time_ms,
                    "end_ms": None,
                    "kind": "hold",
                }
                notes.append(note)
                head_entries[note_index] = note
                pending_heads[lane].append(note)
                note_index += 1
            elif note_kind == _OSU_NOTE_HOLD_TAIL:
                if not pending_heads[lane]:
                    raise ReplayAlignmentError("Baka osu! chart contains an unmatched hold tail.")
                note = pending_heads[lane].pop(0)
                note["end_ms"] = max(float(note["start_ms"]) + 1.0, time_ms)
                tail_entries[note_index] = note
                note_index += 1
            else:
                raise ReplayAlignmentError(f"Baka osu! chart contains unsupported note row type {note_kind}.")

    if any(pending_heads.values()):
        raise ReplayAlignmentError("Baka osu! chart contains a hold head without a matching tail.")
    if any(note["kind"] == "hold" and note["end_ms"] is None for note in notes):
        raise ReplayAlignmentError("Baka osu! chart contains an incomplete hold.")
    return notes, head_entries, tail_entries
