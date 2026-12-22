from __future__ import annotations

import unittest
from types import SimpleNamespace

from backend.app.adapters.osu_stable import (
    OSU_STABLE_ALIGNMENT_RULE_VERSION,
    OsuStableAlignmentError,
    align_osu_stable_replay,
)


def _chart(notes: list[dict], od: float = 8.0) -> dict:
    return {
        "source": "osu",
        "mode": 3,
        "key_count": 4,
        "overall_difficulty": od,
        "chart_hash": "a" * 32,
        "notes": notes,
    }


def _note(note_id: str, lane: int, start: int, end: int | None = None) -> dict:
    return {
        "id": note_id,
        "lane": lane,
        "start_ms": start,
        "end_ms": start if end is None else end,
        "kind": "tap" if end is None else "hold",
    }


def _replay(counts: list[int], mods: int = 0) -> dict:
    return {
        "source": "osu",
        "mode": 3,
        "mods": mods,
        "chart_hash": "a" * 32,
        "judgement_counts": [
            counts[1],
            counts[3],
            counts[4],
            counts[0],
            counts[2],
            counts[5],
        ],
    }


def _raw_match(
    chart: dict,
    head_specs: dict[str, tuple[str, float | None]],
    tail_specs: dict[str, tuple[str, float | None]],
    *,
    chart_time_offset: float = 0.0,
) -> dict:
    rows: dict[float, list[int]] = {}
    for note in chart["notes"]:
        start = float(note["start_ms"])
        row = rows.setdefault(start, [0, 0, 0, 0])
        row[note["lane"]] = 1 if note["kind"] == "tap" else 2
        if note["kind"] == "hold":
            tail_row = rows.setdefault(float(note["end_ms"]), [0, 0, 0, 0])
            tail_row[note["lane"]] = 3

    indices: dict[tuple[str, str], int] = {}
    next_index = 0
    for _, row in sorted(rows.items()):
        for lane, kind in enumerate(row):
            if kind == 0:
                continue
            if kind in (1, 2):
                note = next(
                    note
                    for note in chart["notes"]
                    if note["lane"] == lane
                    and note["kind"] == ("tap" if kind == 1 else "hold")
                    and float(note["start_ms"]) == _
                )
                indices[(note["id"], "head")] = next_index
            else:
                note = next(
                    note
                    for note in chart["notes"]
                    if note["lane"] == lane
                    and note["kind"] == "hold"
                    and float(note["end_ms"]) == _
                )
                indices[(note["id"], "tail")] = next_index
            next_index += 1

    events = []
    for note in chart["notes"]:
        action, press_time = head_specs[note["id"]]
        matched = action != "MISS"
        head_delta = float(press_time) - float(note["start_ms"]) if matched else None
        events.append({
            "index": indices[(note["id"], "head")],
            "time": float(note["start_ms"]) if matched else float(note["start_ms"]) + 180,
            "column": note["lane"],
            "action": action,
            "note_kind": 1 if note["kind"] == "tap" else 2,
            "press_time": press_time,
            "release_time": None,
            "delta": head_delta,
            "head_delta": head_delta,
            "tail_delta": None,
            "hold_state": "MissedHead" if not matched else "Holding",
            "blocked": False,
            "judgement_index": None,
            "notes_map_index": indices[(note["id"], "head")],
        })
        if note["kind"] != "hold":
            continue
        tail_action, release_time = tail_specs[note["id"]]
        actual_release = release_time is not None
        tail_delta = float(release_time) - float(note["end_ms"]) if actual_release else None
        events.append({
            "index": indices[(note["id"], "tail")],
            "time": float(note["end_ms"]) if tail_action != "MISS" else float(note["end_ms"]) + 180,
            "column": note["lane"],
            "action": tail_action,
            "note_kind": 3,
            "press_time": press_time,
            "release_time": release_time,
            "delta": tail_delta,
            "head_delta": head_delta,
            "tail_delta": tail_delta,
            "hold_state": "Released" if tail_action == "RELEASE" else "Dropped",
            "blocked": False,
            "judgement_index": None,
            "notes_map_index": indices[(note["id"], "tail")],
        })
    return {
        "chart": SimpleNamespace(
            column_count=4,
            note_rows=[(time_ms, row) for time_ms, row in sorted(rows.items())],
        ),
        "match": {
            "status": "OK",
            "matched_events": events,
            "note_count": next_index,
            "meta": {"chart_time_offset": chart_time_offset},
        },
    }


class OsuStableAlignmentTests(unittest.TestCase):
    def test_maps_raw_baka_indices_and_preserves_actual_ln_events(self) -> None:
        chart = _chart([
            _note("tap", 0, 1000),
            _note("hold", 1, 1100, 1300),
        ])
        raw_match = _raw_match(
            chart,
            {"tap": ("HIT", 1000), "hold": ("HOLD_HEAD", 1100)},
            {"hold": ("RELEASE", 1300)},
        )

        result = align_osu_stable_replay(chart, _replay([2, 0, 0, 0, 0, 0]), raw_match)

        self.assertTrue(result["validated"])
        self.assertEqual(result["rule_version"], OSU_STABLE_ALIGNMENT_RULE_VERSION)
        self.assertEqual(result["observations"][0]["category"], "320")
        self.assertEqual(result["hold_tails"][0]["category"], "320")
        self.assertEqual(
            [(item["note_id"], item["time_ms"], item["event_time_ms"], item["delta_ms"])
             for item in result["observations"]],
            [("tap", 1000, 1000.0, 0.0), ("hold", 1100, 1100.0, 0.0)],
        )
        self.assertEqual(
            {
                key: result["hold_tails"][0][key]
                for key in ("note_id", "lane", "time_ms", "event_time_ms", "delta_ms", "kind", "matched")
            },
            {
                "note_id": "hold",
                "lane": 1,
                "time_ms": 1300,
                "event_time_ms": 1300.0,
                "delta_ms": 0.0,
                "kind": "hold_tail",
                "matched": True,
            },
        )

    def test_fixed_head_windows_and_asymmetric_late_side(self) -> None:
        cases = (
            (16, "320"),
            (17, "300"),
            (40, "300"),
            (41, "200"),
            (73, "200"),
            (74, "100"),
            (-102, "100"),
            (103, "100"),
            (104, "50"),
            (127, "50"),
            (128, "miss"),
            (164, "miss"),
            (-103, "miss"),
            (165, "miss"),
        )
        for delta_ms, expected_category in cases:
            with self.subTest(delta_ms=delta_ms):
                chart = _chart([_note("tap", 0, 1000)])
                press_time = 1000 - delta_ms
                action = "MISS" if delta_ms in (-103, 165) else "HIT"
                raw_match = _raw_match(chart, {"tap": (action, press_time if action == "HIT" else None)}, {})
                result = align_osu_stable_replay(
                    chart,
                    _replay([0, 0, 0, 0, 0, 0]),
                    raw_match,
                )
                self.assertEqual(result["observations"][0]["category"], expected_category)
                self.assertEqual(
                    result["observations"][0]["delta_ms"],
                    delta_ms if action == "HIT" else None,
                )

    def test_ln_head_tail_mean_and_early_release_miss_boundary(self) -> None:
        chart = _chart([_note("hold", 0, 1000, 2000)])
        raw_match = _raw_match(
            chart,
            {"hold": ("HOLD_HEAD", 1020)},
            {"hold": ("RELEASE", 2030)},
        )
        result = align_osu_stable_replay(chart, _replay([0, 1, 0, 0, 0, 0]), raw_match)
        self.assertEqual(result["hold_tails"][0]["delta_ms"], -30)
        self.assertEqual(result["hold_tails"][0]["category"], "300")

        for release_delta, expected_category in ((-127, "200"), (-128, "miss")):
            with self.subTest(release_delta=release_delta):
                raw_match = _raw_match(
                    chart,
                    {"hold": ("HOLD_HEAD", 1000)},
                    {"hold": ("RELEASE", 2000 + release_delta)},
                )
                result = align_osu_stable_replay(
                    chart,
                    _replay([0, 0, 0, 0, 0, 0]),
                    raw_match,
                )
                self.assertEqual(result["hold_tails"][0]["category"], expected_category)
                self.assertEqual(result["hold_tails"][0]["event_time_ms"], 2000 + release_delta)

    def test_unreleased_hold_overhold_has_no_synthetic_tail_timing(self) -> None:
        chart = _chart([_note("hold", 0, 1000, 2000)])
        raw_match = _raw_match(
            chart,
            {"hold": ("HOLD_HEAD", 1000)},
            {"hold": ("DROP_HOLD", None)},
        )

        result = align_osu_stable_replay(chart, _replay([0, 0, 1, 0, 0, 0]), raw_match)

        tail = result["hold_tails"][0]
        self.assertFalse(tail["matched"])
        self.assertIsNone(tail["event_time_ms"])
        self.assertIsNone(tail["delta_ms"])
        self.assertEqual(tail["category"], "200")

    def test_very_early_dropped_release_keeps_actual_delta_for_miss_judgement(self) -> None:
        chart = _chart([_note("hold", 0, 1000, 2000)])
        raw_match = _raw_match(
            chart,
            {"hold": ("HOLD_HEAD", 1000)},
            {"hold": ("DROP_HOLD", 1835)},
        )

        result = align_osu_stable_replay(
            chart,
            _replay([0, 0, 0, 0, 0, 1]),
            raw_match,
        )

        tail = result["hold_tails"][0]
        self.assertEqual(tail["event_time_ms"], 1835)
        self.assertEqual(tail["delta_ms"], 165)
        self.assertEqual(tail["category"], "miss")

    def test_rejects_mod_offset_and_bad_indices_but_ignores_saved_score_counts(self) -> None:
        chart = _chart([_note("tap", 0, 1000)])
        raw_match = _raw_match(chart, {"tap": ("HIT", 1000)}, {})
        for replay, bad_match, bad_chart in (
            (_replay([1, 0, 0, 0, 0, 0], mods=8), raw_match, chart),
            (_replay([1, 0, 0, 0, 0, 0]), _raw_match(
                chart, {"tap": ("HIT", 1000)}, {}, chart_time_offset=1.0
            ), chart),
            (_replay([1, 0, 0, 0, 0, 0]), raw_match, _chart([
                _note("tap-1", 0, 1000),
                _note("tap-2", 0, 1000),
            ])),
        ):
            with self.subTest(replay=replay, chart=bad_chart):
                with self.assertRaises(OsuStableAlignmentError):
                    align_osu_stable_replay(bad_chart, replay, bad_match)

        mismatched_header = _replay([0, 1, 0, 0, 0, 0])
        mismatched_header["judgement_counts"] = None
        aligned = align_osu_stable_replay(chart, mismatched_header, raw_match)
        self.assertEqual(aligned["observations"][0]["delta_ms"], 0.0)

        corrupted = _raw_match(chart, {"tap": ("HIT", 1000)}, {})
        corrupted["match"]["matched_events"][0]["notes_map_index"] = 99
        with self.assertRaises(OsuStableAlignmentError):
            align_osu_stable_replay(chart, _replay([1, 0, 0, 0, 0, 0]), corrupted)


if __name__ == "__main__":
    unittest.main()
