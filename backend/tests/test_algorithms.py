from __future__ import annotations

import unittest

from backend.app.algorithms import (
    TimeInterval,
    baka_accuracy,
    baka_quadratic_accuracy,
    classify_duration,
    difficulty_accuracy_score,
    merge_intervals,
    segment_note_runs,
    select_by_budget,
    summarize_coverage,
    weighted_fusion,
)


class BakaAccuracyTests(unittest.TestCase):
    def test_lowercase_quadratic_reference_points(self) -> None:
        self.assertEqual(baka_quadratic_accuracy(0, 100), 1.0)
        self.assertEqual(baka_quadratic_accuracy(50, 100), 0.75)
        self.assertEqual(baka_quadratic_accuracy(100, 100), 0.0)
        self.assertEqual(baka_quadratic_accuracy(-100, 100), 0.0)

    def test_baka_e_uses_extended_tail_window(self) -> None:
        events = [
            {"kind": "hold_head", "delta_ms": 0},
            {"kind": "hold_tail", "delta_ms": 75},
        ]
        self.assertAlmostEqual(baka_accuracy(events, 100, include_ln_tails=True), 0.875)
        self.assertEqual(baka_accuracy(events, 100, include_ln_tails=False), 1.0)

    def test_baka_e_tail_misses_at_its_extended_window(self) -> None:
        just_inside = [
            {"kind": "hold_head", "delta_ms": 0},
            {"kind": "hold_tail", "delta_ms": 149.999},
        ]
        at_boundary = [
            {"kind": "hold_head", "delta_ms": 0},
            {"kind": "hold_tail", "delta_ms": 150},
        ]

        self.assertGreater(baka_accuracy(just_inside, 100, include_ln_tails=True), 0.0)
        self.assertEqual(baka_accuracy(at_boundary, 100, include_ln_tails=True), 0.5)

    def test_unmatched_notes_contribute_zero(self) -> None:
        self.assertEqual(
            baka_accuracy(
                [
                    {"kind": "tap", "matched": True, "delta_ms": 0},
                    {"kind": "tap", "matched": False, "delta_ms": None},
                ],
                100,
            ),
            0.5,
        )


class SegmentationTests(unittest.TestCase):
    @staticmethod
    def _note(identifier: str, start_ms: float, end_ms: float | None = None) -> dict[str, object]:
        return {
            "id": identifier,
            "lane": 0,
            "start_ms": start_ms,
            "end_ms": start_ms if end_ms is None else end_ms,
        }

    def test_duration_bucket_edges(self) -> None:
        self.assertIsNone(classify_duration(5.0))
        self.assertEqual(classify_duration(5.001), "burst")
        self.assertEqual(classify_duration(9.999), "burst")
        self.assertEqual(classify_duration(10.0), "regular")
        self.assertEqual(classify_duration(29.999), "regular")
        self.assertEqual(classify_duration(30.0), "endurance")

    def test_gap_strictly_over_two_seconds_splits(self) -> None:
        interval = TimeInterval(0, 5000)
        notes = [
            self._note("first", 0),
            self._note("exact-gap", 2000),
            self._note("over-gap", 4001),
        ]
        pieces = segment_note_runs(notes, interval, break_gap_seconds=2)
        self.assertEqual([[note["id"] for note in piece["notes"]] for piece in pieces], [["first", "exact-gap"], ["over-gap"]])
        self.assertEqual(pieces[0]["end_ms"], 3000.5)
        self.assertEqual(pieces[1]["start_ms"], 3000.5)
        self.assertEqual(pieces[0]["end_ms"] - pieces[0]["start_ms"], 3000.5)
        self.assertEqual(pieces[1]["end_ms"] - pieces[1]["start_ms"], 1999.5)

    def test_edge_blanks_are_preserved_without_merging_long_blank(self) -> None:
        interval = TimeInterval(100, 5000)
        notes = [
            self._note("start", 500, 700),
            self._note("next", 2500),
            self._note("last", 4501, 4700),
        ]
        pieces = segment_note_runs(notes, interval, break_gap_seconds=2)
        self.assertEqual(pieces[0]["start_ms"], 100)
        self.assertEqual(pieces[0]["end_ms"], 3500.5)
        self.assertEqual(pieces[1]["start_ms"], 3500.5)
        self.assertEqual(pieces[-1]["end_ms"], 5000)
        self.assertEqual(len(pieces), 2)

    def test_long_hold_prevents_false_gap_split(self) -> None:
        interval = TimeInterval(0, 15000)
        notes = [
            self._note("hold", 0, 10000),
            self._note("tap-near-head", 500),
            self._note("tap-during-hold", 7001),
            self._note("after-hold", 12001),
        ]
        pieces = segment_note_runs(notes, interval, break_gap_seconds=2)
        self.assertEqual(
            [[note["id"] for note in piece["notes"]] for piece in pieces],
            [["hold", "tap-near-head", "tap-during-hold"], ["after-hold"]],
        )
        self.assertEqual(pieces[0]["end_ms"], 11000.5)
        self.assertEqual(pieces[1]["start_ms"], 11000.5)

    def test_overlapping_classifier_windows_merge(self) -> None:
        merged = merge_intervals([
            TimeInterval(10, 30),
            TimeInterval(20, 40),
            TimeInterval(45, 60),
        ])
        self.assertEqual(merged, [TimeInterval(10, 40), TimeInterval(45, 60)])


class SelectionAndFusionTests(unittest.TestCase):
    def test_selection_is_descending_and_keeps_last_whole_fragment(self) -> None:
        candidates = [
            {"id": "low", "difficulty": 7.0, "duration_seconds": 6.0},
            {"id": "high", "difficulty": 9.0, "duration_seconds": 6.0},
            {"id": "mid", "difficulty": 8.0, "duration_seconds": 5.5},
        ]
        selected, exposure = select_by_budget(candidates, 10, "burst")
        self.assertEqual([fragment["id"] for fragment in selected], ["high", "mid"])
        self.assertEqual(exposure, 11.5)

    def test_weighted_fusion_uses_configured_weight(self) -> None:
        fragments = [
            {"difficulty": 10, "accuracy": 0.8, "duration_seconds": 2, "scorable_notes": 1},
            {"difficulty": 5, "accuracy": 1.0, "duration_seconds": 1, "scorable_notes": 3},
        ]
        self.assertAlmostEqual(weighted_fusion(fragments, "duration"), 7.368421052631579)
        self.assertAlmostEqual(weighted_fusion(fragments, "notes"), 6.052631578947368)

    def test_accuracy_fusion_anchors_at_95_percent(self) -> None:
        for difficulty in (12.5, -12.5, 0.0):
            with self.subTest(difficulty=difficulty):
                self.assertEqual(difficulty_accuracy_score(difficulty, 0.95), difficulty)
        for difficulty in (12.5, 0.0, -12.5):
            with self.subTest(difficulty=difficulty):
                scores = [
                    difficulty_accuracy_score(difficulty, accuracy)
                    for accuracy in (0.0, 0.9, 0.95, 1.0)
                ]
                self.assertEqual(scores, sorted(scores))
        for accuracy in (0.0, 0.9, 0.95, 1.0):
            with self.subTest(accuracy=accuracy):
                scores = [
                    difficulty_accuracy_score(difficulty, accuracy)
                    for difficulty in (-12.5, 0.0, 12.5)
                ]
                self.assertEqual(scores, sorted(scores))
                self.assertEqual(
                    difficulty_accuracy_score(2 * 12.5, accuracy),
                    2 * difficulty_accuracy_score(12.5, accuracy),
                )

    def test_coverage_is_not_a_statistical_confidence_interval(self) -> None:
        result = summarize_coverage(450, 500)
        self.assertEqual(result["coverage"], 0.9)
        self.assertFalse(result["insufficient_data"])
        self.assertTrue(summarize_coverage(449.999, 500)["insufficient_data"])


if __name__ == "__main__":
    unittest.main()
