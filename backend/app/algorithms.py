from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable, Sequence


@dataclass(frozen=True, slots=True)
class TimeInterval:
    start_ms: float
    end_ms: float

    @property
    def duration_seconds(self) -> float:
        return max(0.0, self.end_ms - self.start_ms) / 1000.0


def baka_quadratic_accuracy(delta_ms: float | None, miss_window_ms: float) -> float:
    if delta_ms is None or not math.isfinite(delta_ms) or not math.isfinite(miss_window_ms) or miss_window_ms <= 0:
        return 0.0
    absolute_delta = abs(delta_ms)
    if absolute_delta >= miss_window_ms:
        return 0.0
    ratio = absolute_delta / miss_window_ms
    return max(0.0, 1.0 - ratio * ratio)


def baka_accuracy(
    observations: Sequence[dict[str, Any]],
    miss_window_ms: float,
    include_ln_tails: bool = False,
) -> float | None:
    scores: list[float] = []
    tail_window_ms = miss_window_ms * 1.5
    for observation in observations:
        kind = observation.get("kind", "tap")
        if kind == "hold_tail":
            if not include_ln_tails:
                continue
            window_ms = tail_window_ms
        else:
            window_ms = miss_window_ms
        if observation.get("matched") is False:
            scores.append(0.0)
        else:
            scores.append(baka_quadratic_accuracy(observation.get("delta_ms"), window_ms))
    if not scores:
        return None
    return sum(scores) / len(scores)


def merge_intervals(intervals: Iterable[TimeInterval]) -> list[TimeInterval]:
    ordered = sorted(
        (interval for interval in intervals if interval.end_ms > interval.start_ms),
        key=lambda interval: (interval.start_ms, interval.end_ms),
    )
    if not ordered:
        return []
    merged = [ordered[0]]
    for interval in ordered[1:]:
        previous = merged[-1]
        if interval.start_ms <= previous.end_ms:
            merged[-1] = TimeInterval(previous.start_ms, max(previous.end_ms, interval.end_ms))
        else:
            merged.append(interval)
    return merged


def segment_note_runs(
    notes: Sequence[dict[str, Any]],
    interval: TimeInterval,
    break_gap_seconds: float = 2.0,
) -> list[dict[str, Any]]:
    included = [
        note
        for note in notes
        if interval.start_ms <= float(note["start_ms"]) <= interval.end_ms
    ]
    included.sort(key=lambda note: (float(note["start_ms"]), int(note.get("lane", 0)), str(note["id"])))
    if not included:
        return []

    runs: list[list[dict[str, Any]]] = [[included[0]]]
    run_end_ms = float(included[0].get("end_ms", included[0]["start_ms"]))
    for note in included[1:]:
        note_start_ms = float(note["start_ms"])
        note_end_ms = float(note.get("end_ms", note["start_ms"]))
        gap_ms = note_start_ms - run_end_ms
        if gap_ms > break_gap_seconds * 1000:
            runs.append([note])
            run_end_ms = note_end_ms
        else:
            runs[-1].append(note)
            run_end_ms = max(run_end_ms, note_end_ms)

    split_boundaries = [
        (
            max(
                float(note.get("end_ms", note["start_ms"]))
                for note in runs[index - 1]
            )
            + float(run[0]["start_ms"])
        ) / 2.0
        for index, run in enumerate(runs[1:], start=1)
    ]
    fragments: list[dict[str, Any]] = []
    for run_index, run in enumerate(runs):
        last_note_end = max(
            float(note.get("end_ms", note["start_ms"]))
            for note in run
        )
        start_ms = (
            interval.start_ms
            if run_index == 0
            else max(interval.start_ms, split_boundaries[run_index - 1])
        )
        end_ms = (
            max(interval.end_ms, last_note_end)
            if run_index == len(runs) - 1
            else max(last_note_end, split_boundaries[run_index])
        )
        fragments.append({
            "start_ms": start_ms,
            "end_ms": max(start_ms, end_ms),
            "notes": run,
        })
    return fragments


def classify_duration(
    duration_seconds: float,
    minimum_seconds: float = 5.0,
    burst_max_seconds: float = 10.0,
    regular_max_seconds: float = 30.0,
) -> str | None:
    if duration_seconds <= minimum_seconds:
        return None
    if duration_seconds < burst_max_seconds:
        return "burst"
    if duration_seconds < regular_max_seconds:
        return "regular"
    return "endurance"


def select_by_budget(
    fragments: Sequence[dict[str, Any]],
    target_seconds: float,
    duration_bucket: str,
) -> tuple[list[dict[str, Any]], float]:
    eligible = []
    for fragment in fragments:
        duration = float(fragment["duration_seconds"])
        if duration_bucket == "burst" and 5.0 < duration < 10.0:
            eligible.append(fragment)
        elif duration_bucket == "regular" and duration >= 10.0:
            eligible.append(fragment)
        elif duration_bucket == "endurance" and duration >= 30.0:
            eligible.append(fragment)
    ordered = sorted(
        eligible,
        key=lambda fragment: (
            -float(fragment.get("difficulty", 0.0)),
            str(fragment.get("id", "")),
        ),
    )
    selected: list[dict[str, Any]] = []
    accumulated_seconds = 0.0
    for fragment in ordered:
        if accumulated_seconds >= target_seconds:
            break
        selected.append(fragment)
        accumulated_seconds += float(fragment["duration_seconds"])
    return selected, accumulated_seconds


def difficulty_accuracy_score(difficulty: float, accuracy: float) -> float:
    if not math.isfinite(difficulty) or not math.isfinite(accuracy):
        raise ValueError("Difficulty and accuracy must be finite numbers.")
    return difficulty + abs(difficulty) * (accuracy / 0.95 - 1.0)


def weighted_fusion(fragments: Sequence[dict[str, Any]], weight_by: str = "duration") -> float | None:
    if not fragments:
        return None
    weighted_values: list[tuple[float, float]] = []
    for fragment in fragments:
        accuracy = float(fragment["accuracy"])
        difficulty = float(fragment["difficulty"])
        weight = (
            float(fragment.get("scorable_notes", 0))
            if weight_by == "notes"
            else float(fragment.get("duration_seconds", 0.0))
        )
        if weight > 0 and math.isfinite(accuracy) and math.isfinite(difficulty):
            weighted_values.append((difficulty_accuracy_score(difficulty, accuracy), weight))
    total_weight = sum(weight for _, weight in weighted_values)
    if total_weight <= 0:
        return None
    return sum(value * weight for value, weight in weighted_values) / total_weight


def summarize_coverage(effective_seconds: float, target_seconds: float) -> dict[str, Any]:
    coverage = effective_seconds / target_seconds if target_seconds > 0 else 0.0
    return {
        "effective_seconds": effective_seconds,
        "target_seconds": target_seconds,
        "coverage": coverage,
        "insufficient_data": coverage < 0.9,
    }


def accumulate_exclusions(*reason_groups: dict[str, int]) -> dict[str, int]:
    totals: dict[str, int] = defaultdict(int)
    for group in reason_groups:
        for reason, count in group.items():
            totals[reason] += int(count)
    return dict(sorted(totals.items()))
