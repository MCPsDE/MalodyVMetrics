from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from backend.app.alignment import (
    MALODY_INPUT_MATCH_WINDOW_MS,
    ReplayAlignmentError,
    align_malody_key_replay,
    align_malody_legacy_replay,
    align_osu_replay,
)
from backend.app.baka_toolkit import BakaToolkit
from backend.app.malody_mods import prepare_malody_mod_chart
from backend.app.malody_speed import (
    malody_playback_rate,
    scale_malody_chart_timeline,
    scale_observations_to_playback_time,
)

_BAKA_SOURCE_ROOT = BakaToolkit().source_root


def _timing_for_delta(delta_ms: int, *, hold: bool = False) -> int:
    if abs(delta_ms) > 164:
        raise ValueError(f"Delta {delta_ms} is ignored by Malody.")
    absolute_delta = abs(delta_ms)
    if absolute_delta < 45:
        category = "best"
    elif absolute_delta < 85:
        category = "cool"
    elif absolute_delta < 130:
        category = "good"
    else:
        category = "miss"
    flags = 64 if delta_ms > 0 else 32
    flags |= {"best": 1 << 1, "cool": 1 << 2, "good": 1 << 3, "miss": 1}[category]
    if category == "best" and absolute_delta <= 20:
        flags |= 1 << 26
    if hold:
        flags |= 1 << 23
    return flags


def _record(index: int, time_ms: int, *cells: tuple[str, Any]) -> dict[str, Any]:
    return {
        "time": time_ms,
        "index": index,
        "cells": [{"kind": kind, "value": value} for kind, value in cells],
    }


def _malody_replay(
    records: list[dict[str, Any]],
    *,
    mods: list[str] | None = None,
    score_summary: dict[str, int] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    summary = {"best": 0, "cool": 0, "good": 0, "miss": 0}
    summary.update(score_summary or {})
    return {
        "format": "mrv",
        "mode": 0,
        "mods": mods or [],
        "judge_level": 2,
        "pro_judge": False,
        "custom_judge": "",
        "judge_settings": None,
        "client_version": 0x06070C,
        "records": records,
        "score_summary": summary,
        **overrides,
    }


def _malody_hit(
    note_id: str,
    lane: int,
    start_ms: int,
    delta_ms: int,
    *,
    record_index: int = 0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    press_time = start_ms - delta_ms
    record = _record(
        record_index,
        press_time,
        ("indexed_down", lane),
        (
            "hit_note",
            {"index": lane, "result": 1, "timing": _timing_for_delta(delta_ms)},
        ),
    )
    return (
        {
            "id": note_id,
            "lane": lane,
            "start_ms": float(start_ms),
            "end_ms": float(start_ms),
            "kind": "tap",
        },
        record,
    )


def _malody_chart(*notes: dict[str, Any]) -> dict[str, Any]:
    return {"source": "malody", "mode": 0, "key_count": 4, "notes": list(notes)}


class MalodyAlignmentTests(unittest.TestCase):
    @staticmethod
    def _legacy_confirmation() -> dict[str, Any]:
        return {
            "file_sha256": "legacy-test-sha",
            "identity_confirmed": True,
            "mods_confirmed": True,
            "key_to_lane": {"10": 0, "20": 1, "30": 2, "40": 3},
        }

    def test_legacy_mr_uses_key_events_and_ignores_version_and_judgement_metadata(self) -> None:
        chart = _malody_chart({
            "id": "tap",
            "lane": 0,
            "start_ms": 1000.0,
            "end_ms": 1000.0,
            "kind": "tap",
        })
        replay = {
            "format": "mr",
            "source": "malody",
            "mode": 0,
            "mods": [],
            "client_version": -1,
            "judge_level": 99,
            "pro_judge": True,
            "custom_judge": "custom",
            "score_summary": {"best": -1},
            "player_name": "Manual Player",
            "file_fingerprint": "legacy-test-sha",
            "legacy_confirmation": self._legacy_confirmation(),
            "records": [
                _record(0, 1000, ("input_down", 10)),
                _record(1, 1100, ("input_up", 10)),
            ],
        }

        result = align_malody_legacy_replay(chart, replay)

        self.assertTrue(result["validated"])
        self.assertEqual(result["observations"][0]["delta_ms"], 0.0)
        self.assertEqual(result["observations"][0]["event_time_ms"], 1000.0)
        self.assertTrue(result["observations"][0]["matched"])
        self.assertEqual(result["hold_tails"], [])

    def test_legacy_mr_rejects_taps_mod_even_with_confirmation(self) -> None:
        note, _ = _malody_hit("tap", 0, 1000, 0)
        replay = {
            "format": "mr",
            "source": "malody",
            "mode": 0,
            "mods": ["Taps"],
            "player_name": "Manual Player",
            "file_fingerprint": "legacy-test-sha",
            "legacy_confirmation": self._legacy_confirmation(),
            "records": [
                _record(0, 1000, ("input_down", 10)),
                _record(1, 1100, ("input_up", 10)),
            ],
        }
        with self.assertRaisesRegex(ReplayAlignmentError, "不支持"):
            align_malody_legacy_replay(_malody_chart(note), replay)

    def test_legacy_mr_ignores_count_mismatch_but_still_rejects_holds(self) -> None:
        chart = _malody_chart({
            "id": "tap",
            "lane": 0,
            "start_ms": 1000.0,
            "end_ms": 1000.0,
            "kind": "tap",
        })
        replay = {
            "format": "mr",
            "source": "malody",
            "mode": 0,
            "mods": [],
            "client_version": 0x06070C,
            "judge_level": 2,
            "score_summary": {"best": 0, "cool": 1, "good": 0, "miss": 0},
            "player_name": "Manual Player",
            "file_fingerprint": "legacy-test-sha",
            "legacy_confirmation": self._legacy_confirmation(),
            "records": [
                _record(0, 1000, ("input_down", 10)),
                _record(1, 1100, ("input_up", 10)),
            ],
        }
        result = align_malody_legacy_replay(chart, replay)
        self.assertTrue(result["observations"][0]["matched"])
        self.assertEqual(result["observations"][0]["delta_ms"], 0.0)

        hold_chart = _malody_chart({
            "id": "hold",
            "lane": 0,
            "start_ms": 1000.0,
            "end_ms": 2000.0,
            "kind": "hold",
        })
        with self.assertRaisesRegex(ReplayAlignmentError, "含 LN"):
            align_malody_legacy_replay(hold_chart, replay)

    def test_legacy_mr_uses_own_input_window_and_rejects_unknown_events(self) -> None:
        note = {
            "id": "late",
            "lane": 0,
            "start_ms": 1000.0,
            "end_ms": 1000.0,
            "kind": "tap",
        }
        replay = {
            "format": "mr",
            "source": "malody",
            "mode": 0,
            "mods": [],
            "client_version": -1,
            "judge_level": 99,
            "pro_judge": True,
            "score_summary": {},
            "player_name": "Manual Player",
            "file_fingerprint": "legacy-sha",
            "legacy_confirmation": {
                **self._legacy_confirmation(),
                "file_sha256": "legacy-sha",
            },
            "records": [
                _record(0, 1169, ("input_down", 10)),
                _record(1, 1170, ("input_up", 10)),
            ],
        }
        aligned = align_malody_legacy_replay(_malody_chart(note), replay)
        self.assertEqual(aligned["observations"][0]["delta_ms"], -169.0)

        invalid_replay = {
            **replay,
            "records": [_record(0, 1000, ("legacy_event", {"record_type": 4}))],
        }
        with self.assertRaisesRegex(ReplayAlignmentError, "无法解释"):
            align_malody_legacy_replay(_malody_chart(note), invalid_replay)

    def test_legacy_mr_version_and_recorded_judgement_do_not_change_input_alignment(self) -> None:
        note = {
            "id": "boundary",
            "lane": 0,
            "start_ms": 1000.0,
            "end_ms": 1000.0,
            "kind": "tap",
        }
        replay = {
            "format": "mr",
            "source": "malody",
            "mode": 0,
            "mods": [],
            "client_version": 0x060320,
            "judge_level": 99,
            "score_summary": {},
            "pro_judge": True,
            "player_name": "Manual Player",
            "file_fingerprint": "legacy-sha",
            "legacy_confirmation": {
                **self._legacy_confirmation(),
                "file_sha256": "legacy-sha",
            },
            "records": [
                _record(0, 830, ("input_down", 10)),
                _record(1, 930, ("input_up", 10)),
            ],
        }
        aligned = align_malody_legacy_replay(_malody_chart(note), replay)
        self.assertTrue(aligned["observations"][0]["matched"])
        self.assertEqual(aligned["observations"][0]["delta_ms"], 170.0)

    def test_legacy_mr_flip_maps_input_lane_to_flipped_chart_lane(self) -> None:
        note = {
            "id": "flipped",
            "lane": 0,
            "start_ms": 1000.0,
            "end_ms": 1000.0,
            "kind": "tap",
        }
        confirmation = {
            **self._legacy_confirmation(),
            "file_sha256": "legacy-sha",
            "key_to_lane": {"10": 3, "20": 2, "30": 1, "40": 0},
        }
        replay = {
            "format": "mr",
            "source": "malody",
            "mode": 0,
            "mods": ["Flip"],
            "player_name": "Manual Player",
            "file_fingerprint": "legacy-sha",
            "legacy_confirmation": confirmation,
            "records": [
                _record(0, 990, ("input_down", 10)),
                _record(1, 1010, ("input_up", 10)),
            ],
        }

        aligned = align_malody_legacy_replay(_malody_chart(note), replay)

        self.assertEqual(aligned["observations"][0]["lane"], 0)
        self.assertTrue(aligned["observations"][0]["matched"])
        self.assertEqual(aligned["observations"][0]["delta_ms"], 10.0)

    def test_baka_input_window_preserves_signed_deltas_in_both_directions(self) -> None:
        for delta_ms in (-200, -199, 0, 199, 200):
            with self.subTest(delta_ms=delta_ms):
                note = {
                    "id": "n1",
                    "lane": 0,
                    "start_ms": 1000.0,
                    "end_ms": 1000.0,
                    "kind": "tap",
                }
                record = _record(
                    0,
                    1000 - delta_ms,
                    ("indexed_down", 0),
                    ("hit_note", {"index": 99, "result": -99, "timing": -1}),
                )
                result = align_malody_key_replay(
                    _malody_chart(note),
                    _malody_replay(
                        [record],
                        client_version=-1,
                        judge_level=99,
                        pro_judge=True,
                        custom_judge="custom",
                        score_summary={"best": -1, "miss": 999},
                    ),
                )
                self.assertEqual(result["observations"][0]["delta_ms"], delta_ms)
                self.assertEqual(result["observations"][0]["category"], "hit")
                self.assertEqual(result["input_match_window_ms"], MALODY_INPUT_MATCH_WINDOW_MS)

    def test_input_outside_own_matching_window_is_an_unmatched_note(self) -> None:
        note = {
            "id": "n1",
            "lane": 0,
            "start_ms": 1000.0,
            "end_ms": 1000.0,
            "kind": "tap",
        }
        for delta_ms in (200, 201, -200, -201):
            with self.subTest(delta_ms=delta_ms):
                record = _record(0, 1000 - delta_ms, ("indexed_down", 0))
                observation = align_malody_key_replay(
                    _malody_chart(note),
                    _malody_replay([record], score_summary={}),
                )["observations"][0]
                self.assertEqual(observation["matched"], abs(delta_ms) <= 200)
                self.assertEqual(observation["delta_ms"], delta_ms if abs(delta_ms) <= 200 else None)

    def test_recorded_judgement_category_and_flags_are_ignored(self) -> None:
        note, record = _malody_hit("n1", 0, 1000, 25)
        record["cells"][1]["value"] = {"index": 99, "result": 0, "timing": 0}
        result = align_malody_key_replay(
            _malody_chart(note),
            _malody_replay([record], score_summary={"best": 0, "miss": -200}),
        )
        self.assertEqual(result["observations"][0]["delta_ms"], 25)

    def test_absent_or_malformed_hit_note_payload_does_not_block_input_alignment(self) -> None:
        note, record = _malody_hit("n1", 0, 1000, 25)
        record["cells"][1]["value"] = None
        result = align_malody_key_replay(
            _malody_chart(note),
            _malody_replay([record], score_summary=None),
        )
        self.assertEqual(result["observations"][0]["delta_ms"], 25)

    def test_delta_is_reconstructed_from_chart_time_and_strike_event(self) -> None:
        note, record = _malody_hit("n1", 0, 1000, 25)
        record["cells"][1]["value"]["timing"] ^= 1 << 6
        result = align_malody_key_replay(
            _malody_chart(note),
            _malody_replay([record], score_summary={"cool": 800}),
        )
        observation = result["observations"][0]
        self.assertEqual(observation["event_time_ms"], 975)
        self.assertEqual(observation["time_ms"] - observation["event_time_ms"], observation["delta_ms"])

    def test_flip_maps_replay_lane_back_to_chart_lane(self) -> None:
        note, record = _malody_hit("n1", 0, 1000, -10)
        record["cells"][0]["value"] = 3
        record["cells"][1]["value"]["index"] = 3
        result = align_malody_key_replay(
            _malody_chart(note),
            _malody_replay([record], mods=["Flip"], score_summary={"best": 1}),
        )
        self.assertEqual(result["observations"][0]["lane"], 0)
        self.assertEqual(result["observations"][0]["delta_ms"], -10)

    def test_const_preserves_replay_judge_clock_timing(self) -> None:
        note, record = _malody_hit("n1", 1, 1000, 25)
        chart = _malody_chart(note)
        replay = _malody_replay([record], score_summary={"best": 1})

        plain = align_malody_key_replay(chart, replay)
        const = align_malody_key_replay(
            chart,
            {**replay, "mods": ["Const"]},
        )

        self.assertEqual(const["observations"], plain["observations"])
        self.assertEqual(const["observations"][0]["delta_ms"], 25)

    def test_taps_and_holds_mods_keep_heads_but_make_canonical_tails_unscorable(self) -> None:
        chart = _malody_chart(
            {
                "id": "canonical-hold",
                "lane": 0,
                "start_ms": 100.0,
                "end_ms": 500.0,
                "kind": "hold",
            },
            {
                "id": "canonical-tap",
                "lane": 1,
                "start_ms": 200.0,
                "end_ms": 200.0,
                "kind": "tap",
            },
        )
        records = [
            _record(0, 100, ("indexed_down", 0)),
            _record(1, 200, ("indexed_down", 1)),
            _record(2, 500, ("indexed_up", 0)),
            _record(3, 600, ("indexed_up", 1)),
        ]

        for mod in ("Taps", "Holds"):
            with self.subTest(mod=mod):
                result = align_malody_key_replay(
                    chart,
                    _malody_replay(records, mods=[mod]),
                )
                heads = {observation["note_id"]: observation for observation in result["observations"]}
                self.assertTrue(heads["canonical-hold"]["matched"])
                self.assertEqual(heads["canonical-hold"]["delta_ms"], 0.0)
                self.assertEqual(heads["canonical-hold"]["kind"], "hold_head")
                self.assertTrue(heads["canonical-tap"]["matched"])
                self.assertEqual(heads["canonical-tap"]["delta_ms"], 0.0)
                self.assertEqual(len(result["hold_tails"]), 1)
                tail = result["hold_tails"][0]
                self.assertFalse(tail["scorable"])
                self.assertFalse(tail["matched"])
                self.assertIsNone(tail["event_time_ms"])
                self.assertIsNone(tail["delta_ms"])
                self.assertEqual(
                    tail["missing_reason"],
                    f"unreliable_under_{mod.casefold()}_mod",
                )

    def test_reproducible_malody_mods_align_against_transformed_charts(self) -> None:
        cases = (
            (
                "Luck",
                [
                    {
                        "id": "luck-note",
                        "lane": 0,
                        "start_ms": 1000.0,
                        "end_ms": 1000.0,
                        "kind": "tap",
                        "beat_denominator": 1,
                        "mod_start_offset_ms": 1000,
                        "mod_end_offset_ms": 1000,
                    },
                ],
                1,
                [1],
            ),
            (
                "Less",
                [
                    {
                        "id": "removed-note",
                        "lane": 0,
                        "start_ms": 1000.0,
                        "end_ms": 1000.0,
                        "kind": "tap",
                        "beat_denominator": 5,
                        "mod_start_offset_ms": 1000,
                        "mod_end_offset_ms": 1000,
                    },
                    {
                        "id": "kept-note",
                        "lane": 1,
                        "start_ms": 2000.0,
                        "end_ms": 2000.0,
                        "kind": "tap",
                        "beat_denominator": 1,
                        "mod_start_offset_ms": 2000,
                        "mod_end_offset_ms": 2000,
                    },
                ],
                None,
                [1],
            ),
            (
                "Thumb",
                [
                    {
                        "id": f"thumb-{lane}",
                        "lane": lane,
                        "start_ms": 1000.0,
                        "end_ms": 1000.0,
                        "kind": "tap",
                        "beat_denominator": 1,
                        "mod_start_offset_ms": 1000,
                        "mod_end_offset_ms": 1000,
                    }
                    for lane in range(4)
                ],
                None,
                [0, 1],
            ),
        )
        for mod, notes, random_seed, expected_lanes in cases:
            with self.subTest(mod=mod):
                chart = {
                    **_malody_chart(*notes),
                    "main_bpm": 120.0,
                    "timing_points": [{"offset_ms": 0.0, "bpm": 120.0}],
                    "classifier_origin_ms": min(note["start_ms"] for note in notes),
                }
                replay = _malody_replay(
                    [
                        _record(
                            index,
                            1000 if mod != "Less" else 2000,
                            ("indexed_down", lane),
                        )
                        for index, lane in enumerate(expected_lanes)
                    ],
                    mods=[mod],
                    random_seed=random_seed,
                    has_random_seed=random_seed is not None,
                )
                transformed = prepare_malody_mod_chart(chart, replay)
                mapping = transformed["malody_mod_transform"]["lane_mapping"]
                aligned = align_malody_key_replay(
                    transformed,
                    replay,
                    mod_transforms={
                        "chart_transformed": True,
                        "source_lane_mapping": mapping["source_to_play_lane"],
                    },
                )

                self.assertEqual(
                    {observation["lane"] for observation in aligned["observations"]},
                    set(expected_lanes),
                )
                self.assertTrue(all(observation["matched"] for observation in aligned["observations"]))
                self.assertEqual(
                    {observation["note_id"] for observation in aligned["observations"]},
                    {note["id"] for note in transformed["notes"]},
                )

    def test_malody_replay_aligns_exact_hash_matched_imported_osu_four_key_chart(self) -> None:
        note, record = _malody_hit("osu-n1", 2, 1000, -18)
        chart = {
            **_malody_chart(note),
            "source": "osu",
            "mode": 3,
        }

        result = align_malody_key_replay(
            chart,
            _malody_replay([record], score_summary={"best": 1}),
        )

        self.assertTrue(result["validated"])
        self.assertEqual(result["observations"][0]["note_id"], "osu-n1")
        self.assertEqual(result["observations"][0]["delta_ms"], -18)

    def test_malody_speed_and_death_mods_keep_recorded_judge_clock(self) -> None:
        note, record = _malody_hit("n1", 1, 1000, 25)
        chart = _malody_chart(note)
        plain = align_malody_key_replay(
            chart,
            _malody_replay([record]),
        )
        for mod in ("Dash", "Rush", "Slow", "Death"):
            with self.subTest(mod=mod):
                aligned = align_malody_key_replay(
                    chart,
                    _malody_replay([record], mods=[mod]),
                )
                self.assertEqual(aligned["observations"], plain["observations"])

    def test_playback_speed_sources_and_scaled_imported_osu_timeline(self) -> None:
        self.assertEqual(malody_playback_rate(_malody_replay([], mods=["Dash"])), 1.2)
        self.assertEqual(malody_playback_rate(_malody_replay([], mods=["Rush"])), 1.5)
        self.assertEqual(malody_playback_rate(_malody_replay([], mods=["Slow"])), 0.8)
        self.assertEqual(
            malody_playback_rate(_malody_replay([], custom_judge="S0.60")),
            0.6,
        )
        self.assertEqual(
            malody_playback_rate(_malody_replay([], judge_settings={"speed": 0.8}, mods=["Rush"])),
            0.8,
        )
        chart = {
            "source": "osu",
            "notes": [{"id": "note", "lane": 0, "start_ms": 1500.0, "end_ms": 1500.0, "kind": "tap"}],
            "timing_points": [{"offset_ms": 0.0, "bpm": 120.0}],
            "classifier_origin_ms": 1500.0,
            "main_bpm": 120.0,
        }
        scaled = scale_malody_chart_timeline(chart, 1.5)
        self.assertEqual(scaled["notes"][0]["start_ms"], 1000.0)
        self.assertEqual(scaled["timing_points"][0], {"offset_ms": 0.0, "bpm": 180.0})
        self.assertEqual(scaled["classifier_origin_ms"], 1000.0)
        observations = [{"time_ms": 1500.0, "event_time_ms": 1500.0, "delta_ms": 0.0}]
        self.assertEqual(
            scale_observations_to_playback_time(observations, 1.5),
            [{"time_ms": 1000.0, "event_time_ms": 1000.0, "delta_ms": 0.0}],
        )

    def test_auto_miss_matches_one_overdue_note_without_inventing_delta(self) -> None:
        note = {
            "id": "missed",
            "lane": 2,
            "start_ms": 1000.0,
            "end_ms": 1000.0,
            "kind": "tap",
        }
        replay = _malody_replay(
            [_record(0, 1201, ("hit_note", {"index": 2, "result": 0, "timing": 33}))],
            score_summary={"miss": 1},
        )
        result = align_malody_key_replay(_malody_chart(note), replay)
        self.assertFalse(result["observations"][0]["matched"])
        self.assertIsNone(result["observations"][0]["delta_ms"])
        self.assertEqual(result["observations"][0]["category"], "miss")

    def test_multiple_overdue_notes_miss_in_lane_queue_order(self) -> None:
        notes = [
            {"id": "first", "lane": 0, "start_ms": 0.0, "end_ms": 0.0, "kind": "tap"},
            {"id": "second", "lane": 0, "start_ms": 100.0, "end_ms": 100.0, "kind": "tap"},
        ]
        replay = _malody_replay(
            [
                _record(
                    0,
                    301,
                    ("hit_note", {"index": 0, "result": 0, "timing": 33}),
                    ("hit_note", {"index": 0, "result": 0, "timing": 33}),
                )
            ],
            score_summary={"miss": 2},
        )
        result = align_malody_key_replay(_malody_chart(*notes), replay)
        self.assertEqual(
            [item["note_id"] for item in result["observations"]],
            ["first", "second"],
        )
        self.assertTrue(all(item["category"] == "miss" for item in result["observations"]))

    def test_overlapping_hit_windows_still_use_the_lane_queue_head(self) -> None:
        notes = [
            {"id": "first", "lane": 0, "start_ms": 1000.0, "end_ms": 1000.0, "kind": "tap"},
            {"id": "second", "lane": 0, "start_ms": 1050.0, "end_ms": 1050.0, "kind": "tap"},
        ]
        result = align_malody_key_replay(
            _malody_chart(*notes),
            _malody_replay(
                [
                    _record(
                        0,
                        990,
                        ("indexed_down", 0),
                        ("hit_note", {"index": 0, "result": 1, "timing": _timing_for_delta(10)}),
                    ),
                    _record(1, 991, ("indexed_up", 0)),
                    _record(
                        2,
                        1040,
                        ("indexed_down", 0),
                        ("hit_note", {"index": 0, "result": 1, "timing": _timing_for_delta(10)}),
                    ),
                ],
                score_summary={"best": 2},
            ),
        )
        observations = {item["note_id"]: item for item in result["observations"]}
        self.assertEqual(observations["first"]["delta_ms"], 10)
        self.assertEqual(observations["second"]["delta_ms"], 10)

    def test_duplicate_raw_key_event_is_ignored_when_unique_indexed_pair_exists(self) -> None:
        note, record = _malody_hit("tap", 0, 1000, 10)
        record["cells"].insert(1, {"kind": "key_down", "value": 97})
        result = align_malody_key_replay(
            _malody_chart(note),
            _malody_replay([record], score_summary={"best": 1}),
        )
        self.assertEqual(result["observations"][0]["delta_ms"], 10)

    def test_raw_only_key_event_is_rejected(self) -> None:
        note = {"id": "tap", "lane": 0, "start_ms": 1000.0, "end_ms": 1000.0, "kind": "tap"}
        replay = _malody_replay(
            [
                _record(
                    0,
                    990,
                    ("key_down", 97),
                    ("hit_note", {"index": 0, "result": 1, "timing": _timing_for_delta(10)}),
                )
            ],
            score_summary={"best": 1},
        )
        with self.assertRaisesRegex(ReplayAlignmentError, "只有原始键码"):
            align_malody_key_replay(_malody_chart(note), replay)

    def test_unmatched_raw_key_cells_are_non_authoritative_when_indexed_input_exists(self) -> None:
        note, record = _malody_hit("tap", 0, 1000, 10)
        record["cells"].extend(
            [
                {"kind": "key_down", "value": 97},
                {"kind": "key_down", "value": 97},
            ]
        )
        result = align_malody_key_replay(
            _malody_chart(note),
            _malody_replay([record], score_summary={"best": 1}),
        )
        self.assertEqual(result["observations"][0]["event_time_ms"], 990)
        self.assertEqual(result["non_authoritative_raw_input_count"], 2)

    def test_hold_tail_uses_explicit_release_event_not_key_state(self) -> None:
        note = {
            "id": "hold",
            "lane": 1,
            "start_ms": 100.0,
            "end_ms": 1000.0,
            "kind": "hold",
        }
        replay = _malody_replay(
            [
                _record(
                    0,
                    100,
                    ("indexed_down", 1),
                    ("hit_note", {"index": 1, "result": 1, "timing": _timing_for_delta(0, hold=True)}),
                ),
                _record(
                    1,
                    950,
                    ("indexed_up", 1),
                    ("hit_note", {"index": 1, "result": 2, "timing": 1 << 11}),
                ),
            ],
            score_summary={"best": 1},
        )
        result = align_malody_key_replay(_malody_chart(note), replay)
        self.assertEqual(len(result["hold_tails"]), 1)
        self.assertTrue(result["hold_tails"][0]["matched"])
        self.assertEqual(result["hold_tails"][0]["delta_ms"], 50.0)
        self.assertEqual(result["hold_tails"][0]["event_time_ms"], 950)

    def test_flip_maps_explicit_hold_release_to_original_chart_lane(self) -> None:
        note = {
            "id": "flipped-hold",
            "lane": 0,
            "start_ms": 100.0,
            "end_ms": 1000.0,
            "kind": "hold",
        }
        replay = _malody_replay(
            [
                _record(
                    0,
                    100,
                    ("indexed_down", 3),
                    ("hit_note", {"index": 3, "result": 1, "timing": _timing_for_delta(0, hold=True)}),
                ),
                _record(
                    1,
                    950,
                    ("indexed_up", 3),
                    ("hit_note", {"index": 3, "result": 2, "timing": 1 << 11}),
                ),
            ],
            mods=["Flip"],
            score_summary={"best": 1},
        )
        result = align_malody_key_replay(_malody_chart(note), replay)
        self.assertEqual(result["hold_tails"][0]["lane"], 0)
        self.assertEqual(result["hold_tails"][0]["delta_ms"], 50.0)

    def test_default_hold_end_state_does_not_imply_zero_tail_delta(self) -> None:
        note = {
            "id": "held",
            "lane": 1,
            "start_ms": 100.0,
            "end_ms": 1000.0,
            "kind": "hold",
        }
        replay = _malody_replay(
            [
                _record(
                    0,
                    100,
                    ("indexed_down", 1),
                    ("hit_note", {"index": 1, "result": 1, "timing": _timing_for_delta(0, hold=True)}),
                ),
                _record(1, 1001, ("hit_note", {"index": 1, "result": 4, "timing": 1 << 11})),
                _record(2, 1010, ("indexed_up", 1)),
            ],
            score_summary={"best": 1},
        )
        result = align_malody_key_replay(_malody_chart(note), replay)
        self.assertTrue(result["hold_tails"][0]["matched"])
        self.assertEqual(result["hold_tails"][0]["delta_ms"], -10.0)
        self.assertEqual(result["hold_tails"][0]["tail_evidence"], "indexed_up")

    def test_hold_early_uses_the_explicit_release_timestamp(self) -> None:
        note = {
            "id": "early",
            "lane": 1,
            "start_ms": 100.0,
            "end_ms": 1000.0,
            "kind": "hold",
        }
        replay = _malody_replay(
            [
                _record(
                    0,
                    100,
                    ("indexed_down", 1),
                    ("hit_note", {"index": 1, "result": 1, "timing": _timing_for_delta(0, hold=True)}),
                ),
                _record(1, 800, ("indexed_up", 1), ("hit_note", {"index": 1, "result": 2, "timing": 1 << 18})),
            ],
            score_summary={"best": 1},
        )
        result = align_malody_key_replay(_malody_chart(note), replay)
        self.assertTrue(result["hold_tails"][0]["matched"])
        self.assertEqual(result["hold_tails"][0]["delta_ms"], 200.0)
        self.assertEqual(result["hold_tails"][0]["category"], "release_early")
        self.assertEqual(result["hold_tails"][0]["event_time_ms"], 800)

    def test_overlapping_same_lane_holds_are_explicitly_unscorable(self) -> None:
        first = {"id": "first-hold", "lane": 0, "start_ms": 100.0, "end_ms": 500.0, "kind": "hold"}
        second = {"id": "second-hold", "lane": 0, "start_ms": 300.0, "end_ms": 400.0, "kind": "hold"}
        result = align_malody_key_replay(
            _malody_chart(first, second),
            _malody_replay(
                [
                    _record(
                        0,
                        100,
                        ("indexed_down", 0),
                        ("hit_note", {"index": 0, "result": 1, "timing": _timing_for_delta(0, hold=True)}),
                    ),
                    _record(
                        1,
                        200,
                        ("indexed_up", 0),
                        ("hit_note", {"index": 0, "result": 2, "timing": 1 << 18}),
                    ),
                    _record(
                        2,
                        300,
                        ("indexed_down", 0),
                        ("hit_note", {"index": 0, "result": 1, "timing": _timing_for_delta(0, hold=True)}),
                    ),
                    _record(3, 350, ("indexed_up", 0)),
                ],
                score_summary={"best": 2},
            ),
        )
        tails = {tail["note_id"]: tail for tail in result["hold_tails"]}
        self.assertEqual(set(tails), {"first-hold", "second-hold"})
        self.assertTrue(all(not tail["scorable"] for tail in tails.values()))
        self.assertTrue(all(tail["delta_ms"] is None for tail in tails.values()))
        self.assertTrue(all(
            tail["missing_reason"] == "overlapping_same_lane_holds"
            for tail in tails.values()
        ))

    def test_missed_hold_head_has_unmatched_tail_without_fake_delta(self) -> None:
        note = {
            "id": "missed-hold",
            "lane": 0,
            "start_ms": 100.0,
            "end_ms": 1000.0,
            "kind": "hold",
        }
        replay = _malody_replay(
            [_record(0, 231, ("hit_note", {"index": 0, "result": 0, "timing": 33}))],
            score_summary={"miss": 1},
        )
        result = align_malody_key_replay(_malody_chart(note), replay)
        self.assertFalse(result["hold_tails"][0]["matched"])
        self.assertIsNone(result["hold_tails"][0]["delta_ms"])
        self.assertIsNone(result["hold_tails"][0]["event_time_ms"])
        self.assertEqual(result["hold_tails"][0]["category"], "missed_head")

    def test_judgement_configuration_does_not_change_input_alignment(self) -> None:
        note, record = _malody_hit("n1", 0, 1000, 0)
        replay = _malody_replay(
            [record],
            judge_level=99,
            pro_judge=True,
            custom_judge="custom",
            judge_settings={"judge_at_end": True, "miss_window": 1},
            score_summary={"best": -1},
        )
        result = align_malody_key_replay(_malody_chart(note), replay)
        self.assertEqual(result["observations"][0]["delta_ms"], 0)

    def test_client_version_is_diagnostic_only(self) -> None:
        note, record = _malody_hit("n1", 0, 1000, 0)
        chart = _malody_chart(note)
        results = [
            align_malody_key_replay(
                chart,
                _malody_replay([record], client_version=client_version, score_summary={}),
            )["observations"]
            for client_version in (None, "unrecognized", 0, 0x06070B, 0x06072B, 0xFFFFFFFF)
        ]
        self.assertTrue(all(result == results[0] for result in results[1:]))


class OsuAlignmentTests(unittest.TestCase):
    @staticmethod
    def _toolkit(
        *,
        events: list[dict[str, Any]] | None = None,
    ) -> SimpleNamespace:
        chart = SimpleNamespace(
            column_count=4,
            note_rows=[
                (100, [1, 0, 0, 0]),
                (200, [0, 2, 0, 0]),
                (500, [0, 3, 0, 0]),
            ],
        )
        aligned = {
            "chart": chart,
            "match": {"matched_events": events or []},
            "score": {"status": "OK"},
            "algorithm_fingerprint": "test",
        }
        return SimpleNamespace(
            align_osu_replay=lambda **_: aligned,
        )

    def test_note_kind_constants_map_tap_hold_head_and_hold_tail(self) -> None:
        events = [
            {"action": "HIT", "column": 0, "time": 100, "note_kind": 1, "notes_map_index": 0, "delta": 0},
            {"action": "HOLD_HEAD", "column": 1, "time": 200, "note_kind": 2, "notes_map_index": 1, "delta": 25},
            {"action": "RELEASE", "column": 1, "time": 500, "note_kind": 3, "notes_map_index": 2, "delta": -50},
        ]
        result = align_osu_replay("map.osu", "replay.osr", self._toolkit(events=events))
        observations = {item["kind"]: item for item in result["observations"]}
        self.assertEqual(observations["tap"]["delta_ms"], 0.0)
        self.assertEqual(observations["hold_head"]["delta_ms"], -25.0)
        self.assertEqual(result["hold_tails"][0]["delta_ms"], 50.0)

    def test_osu_head_and_tail_delta_signs_are_normalized_for_early_and_late(self) -> None:
        for matcher_head_delta in (-25, 25):
            for matcher_tail_delta in (-50, 50):
                with self.subTest(
                    matcher_head_delta=matcher_head_delta,
                    matcher_tail_delta=matcher_tail_delta,
                ):
                    events = [
                        {
                            "action": "HIT",
                            "column": 0,
                            "time": 100,
                            "note_kind": 1,
                            "notes_map_index": 0,
                            "delta": 0,
                        },
                        {
                            "action": "HOLD_HEAD",
                            "column": 1,
                            "time": 200,
                            "note_kind": 2,
                            "notes_map_index": 1,
                            "delta": matcher_head_delta,
                        },
                        {
                            "action": "RELEASE",
                            "column": 1,
                            "time": 500,
                            "note_kind": 3,
                            "notes_map_index": 2,
                            "delta": matcher_tail_delta,
                        },
                    ]
                    result = align_osu_replay(
                        "map.osu",
                        "replay.osr",
                        self._toolkit(events=events),
                    )
                    hold_head = next(
                        item for item in result["observations"] if item["kind"] == "hold_head"
                    )
                    self.assertEqual(hold_head["delta_ms"], -matcher_head_delta)
                    self.assertEqual(result["hold_tails"][0]["delta_ms"], -matcher_tail_delta)

    @unittest.skipUnless(
        _BAKA_SOURCE_ROOT.is_dir(),
        "authorized Baka source checkout is unavailable",
    )
    def test_normalized_early_and_late_deltas_keep_lowercase_baka_score_symmetric(self) -> None:
        toolkit = BakaToolkit()
        scores = [
            toolkit.score_observations(
                [{
                    "note_id": "tap",
                    "kind": "tap",
                    "matched": True,
                    "delta_ms": delta_ms,
                    "time_ms": 100,
                }],
                100,
                include_ln_tails=False,
            )["accuracy_fraction"]
            for delta_ms in (-25, 25)
        ]
        self.assertEqual(scores[0], scores[1])
        self.assertAlmostEqual(scores[0], 0.9375)

    def test_canonical_chart_ids_are_preserved_for_osu_notes(self) -> None:
        canonical = {
            "notes": [
                {"id": "canonical-tap", "lane": 0, "start_ms": 100.9, "end_ms": 100.9, "kind": "tap"},
                {"id": "canonical-hold", "lane": 1, "start_ms": 200.9, "end_ms": 500.9, "kind": "hold"},
            ]
        }
        events = [
            {"action": "HIT", "column": 0, "time": 100, "note_kind": 1, "notes_map_index": 0, "delta": 0},
            {"action": "HOLD_HEAD", "column": 1, "time": 200, "note_kind": 2, "notes_map_index": 1, "delta": 0},
            {"action": "RELEASE", "column": 1, "time": 500, "note_kind": 3, "notes_map_index": 2, "delta": 0},
        ]
        result = align_osu_replay(
            "map.osu",
            "replay.osr",
            self._toolkit(events=events),
            canonical_chart=canonical,
        )
        self.assertEqual(
            {item["note_id"] for item in result["observations"]},
            {"canonical-tap", "canonical-hold"},
        )
        self.assertEqual(result["hold_tails"][0]["note_id"], "canonical-hold")

    def test_osu_hit_without_delta_is_rejected(self) -> None:
        events = [
            {"action": "HIT", "column": 0, "time": 100, "note_kind": 1, "notes_map_index": 0, "delta": None},
            {"action": "HOLD_HEAD", "column": 1, "time": 200, "note_kind": 2, "notes_map_index": 1, "delta": 0},
            {"action": "RELEASE", "column": 1, "time": 500, "note_kind": 3, "notes_map_index": 2, "delta": 0},
        ]
        with self.assertRaisesRegex(ReplayAlignmentError, "timing delta"):
            align_osu_replay("map.osu", "replay.osr", self._toolkit(events=events))

    def test_osu_head_and_tail_misses_remain_unmatched(self) -> None:
        events = [
            {"action": "MISS", "column": 0, "time": 280, "note_kind": 1, "notes_map_index": 0},
            {"action": "MISS", "column": 1, "time": 380, "note_kind": 2, "notes_map_index": 1},
            {"action": "MISS", "column": 1, "time": 680, "note_kind": 3, "notes_map_index": 2},
        ]
        result = align_osu_replay("map.osu", "replay.osr", self._toolkit(events=events))
        self.assertTrue(all(not observation["matched"] for observation in result["observations"]))
        self.assertIsNone(result["observations"][0]["delta_ms"])
        self.assertFalse(result["hold_tails"][0]["matched"])
        self.assertIsNone(result["hold_tails"][0]["delta_ms"])


if __name__ == "__main__":
    unittest.main()
